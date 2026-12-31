#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified ACP (Agent Client Protocol) thin stdio transport & IR translator.

任何支持标准 ACP（JSON-RPC 2.0 over newline-delimited stdio）的官方 CLI
（如 Google Antigravity `agy acp`、Gemini CLI、未来的 Claude Code / Codex ACP 适配）
均可通过本模块的 `AcpStdioClient`、`acp_list_sessions` 与 `translate_acp_notification`
复用同一套握手、会话列举与 6 原语 IR 映射逻辑，避免为每家引擎重复手写 JSON-RPC 框架。
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import uuid
from typing import Any, Callable
from urllib.parse import unquote

from .common import (
    CliEngineAdapter,
    EngineCapabilities,
    _classify_tool_kind,
    _human_tool_title,
    _wrap_windows_argv,
    ensure_subprocess_env,
    ir_message,
    ir_step,
    ir_thought,
    ir_usage,
)

IS_WINDOWS = sys.platform == "win32"
_CREATE_NO_WINDOW = 0x08000000 if IS_WINDOWS else 0


def normalize_acp_cwd(raw_cwd: Any) -> str:
    """规范化 ACP 返回的 cwd（兼容 Windows `/C:/...` 或 `%3A` URI 形态）。"""
    if not isinstance(raw_cwd, str) or not raw_cwd:
        return ""
    text = raw_cwd
    if IS_WINDOWS and re.match(r"^/[A-Za-z](?:%3[Aa]|:)/", text):
        text = unquote(text[1:])
    if "\0" in text:
        return ""
    return text


def _norm_dir_key(path_str: str) -> str:
    p = str(path_str or "").strip().rstrip("\\/")
    return p.lower() if IS_WINDOWS else p


def translate_acp_notification(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """将标准 ACP `session/update` 通知映射为 Modot 6 种通用事件原语（IR）。"""
    if not isinstance(msg, dict) or msg.get("method") != "session/update":
        return []
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    update = params.get("update") if isinstance(params.get("update"), dict) else params
    kind = str(update.get("sessionUpdate") or update.get("type") or "").strip().lower()
    events: list[dict[str, Any]] = []

    if kind in {"agent_thought_chunk", "thought", "reasoning"}:
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else (update.get("text") or "")
        if text:
            ev_t: dict[str, Any] = {"kind": "thought", "text": str(text)}
            if kind == "agent_thought_chunk":
                ev_t["delta"] = True
            events.append(ev_t)
    elif kind in {"agent_message_chunk", "message", "text"}:
        content = update.get("content")
        text = content.get("text") if isinstance(content, dict) else (update.get("text") or "")
        if text:
            events.append({"kind": "message", "text": str(text), "delta": True})
    elif kind in {"tool_call", "tool_call_update"}:
        tid = str(update.get("toolCallId") or update.get("id") or "")
        title = str(update.get("title") or update.get("name") or "工具调用")
        raw_status = str(update.get("status") or ("running" if kind == "tool_call" else "done")).lower()
        status = "done" if raw_status in {"completed", "done", "success"} else (
            "failed" if raw_status in {"failed", "error", "cancelled"} else "running"
        )
        detail = ""
        if isinstance(update.get("rawOutput"), str):
            detail = update["rawOutput"][:240]
        events.append({
            "kind": "step",
            "id": tid,
            "toolKind": str(update.get("kind") or "tool"),
            "title": title,
            "status": status,
            "detail": detail,
        })
    elif kind in {"usage", "usage_update"}:
        events.append({
            "kind": "usage",
            "inputTokens": int(update.get("inputTokens") or 0),
            "outputTokens": int(update.get("outputTokens") or 0),
            "cachedInputTokens": int(update.get("cachedInputTokens") or 0),
            "reasoningTokens": int(update.get("reasoningTokens") or 0),
        })
    return events


class AcpStdioClient:
    """轻量可复用的 ACP stdio JSON-RPC 2.0 客户端。"""

    def __init__(
        self,
        argv: list[str],
        *,
        env: dict[str, str] | None = None,
        kill_fn: Callable[[subprocess.Popen], None] | None = None,
        client_name: str = "modot-cli-bridge",
    ) -> None:
        self._argv = list(argv)
        self._env = env
        self._kill_fn = kill_fn
        self._client_name = client_name
        self._proc: subprocess.Popen | None = None
        self._next_id = 0

    def start(self) -> None:
        if self._proc is not None:
            return
        self._proc = subprocess.Popen(
            self._argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self._env,
            start_new_session=(not IS_WINDOWS),
            creationflags=_CREATE_NO_WINDOW,
        )

    def rpc(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        on_notification: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        if self._proc is None:
            self.start()
        assert self._proc is not None and self._proc.stdin is not None and self._proc.stdout is not None
        self._next_id += 1
        req_id = self._next_id
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}
        self._proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._proc.stdin.flush()
        for raw in self._proc.stdout:
            s = raw.strip()
            if not s:
                continue
            try:
                msg = json.loads(s)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id:
                return msg
            if on_notification is not None and "method" in msg:
                on_notification(msg)
        return None

    def initialize(self) -> dict[str, Any] | None:
        return self.rpc(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": self._client_name, "title": "Modot", "version": "1"},
            },
        )

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if self._kill_fn is not None:
                self._kill_fn(proc)
            else:
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    proc.kill()
        except Exception:
            pass
        for pipe in (proc.stdin, proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass

    def __enter__(self) -> "AcpStdioClient":
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def acp_list_sessions(
    argv: list[str],
    *,
    engine_id: str,
    source_tag: str = "acp",
    cwd: str = "",
    limit: int = 40,
    timeout: float = 4.5,
    env: dict[str, str] | None = None,
    kill_fn: Callable[[subprocess.Popen], None] | None = None,
) -> list[dict[str, Any]] | None:
    """通过标准 ACP `initialize` + `session/list` 在超时保护内列举本机会话。"""
    if not argv:
        return None
    client = AcpStdioClient(argv, env=env, kill_fn=kill_fn)
    result_box: list[list[dict[str, Any]] | None] = [None]

    def _worker() -> None:
        try:
            init = client.initialize()
            if not isinstance(init, dict) or not isinstance(init.get("result"), dict):
                return
            caps = (init["result"].get("agentCapabilities") or {}).get("sessionCapabilities") or {}
            if "list" not in caps:
                return
            listed = client.rpc("session/list", {})
            if not isinstance(listed, dict) or not isinstance(listed.get("result"), dict):
                return
            rows: list[dict[str, Any]] = []
            for sess in listed["result"].get("sessions") or []:
                if not isinstance(sess, dict):
                    continue
                sid = str(sess.get("sessionId") or sess.get("id") or "").strip()
                if not sid:
                    continue
                row_cwd = normalize_acp_cwd(sess.get("cwd"))
                if cwd and row_cwd and _norm_dir_key(row_cwd) != _norm_dir_key(cwd):
                    continue
                rows.append({
                    "id": sid,
                    "engine": engine_id,
                    "title": str(sess.get("title") or "未命名聊天")[:120],
                    "cwd": row_cwd,
                    "updatedAt": sess.get("updatedAt") or "",
                    "source": source_tag,
                })
                if len(rows) >= limit:
                    break
            result_box[0] = rows
        except Exception:
            return

    try:
        client.start()
        t = threading.Thread(target=_worker, daemon=True)
        t.start()
        t.join(timeout=timeout)
        return result_box[0]
    except Exception:
        return None
    finally:
        client.close()


@dataclass(frozen=True)
class AcpEngineSpec:
    """Declarative ACP (Agent Client Protocol) transport & integration specification for an ACP-capable CLI."""

    acp_args: tuple[str, ...] = ("acp",)
    list_sessions_args: tuple[str, ...] = ()
    list_sessions_source_tag: str = "acp"
    step_title_prefix: str = ""
    model_selection_mode: str = "session_set_model"  # "session_set_model" | "argv" | "none"
    auth_probe_mode: str = "cli_subcommand"  # "cli_subcommand" | "local_state" | "acp_init" | "none"
    mcp_injection_mode: str = "none"  # "workspace_overlay" | "temp_mcp_config" | "session_params" | "none"
    mcp_temp_file_prefix: str = "modot-acp-mcp-"
    mcp_allowed_tools_arg: str = ""
    add_dir_flag: str = "--add-dir"
    add_worktree_common_git_dir: bool = False
    supports_warm_pool: bool = False
    supports_approval_turn: bool = True
    supports_session_list: bool = False
    legacy_fallback_supported: bool = True
    disable_env_var: str = "MODOT_CLI_ACP_ASK_DISABLED"


def translate_acp_update_to_ir(
    msg: dict[str, Any],
    *,
    prefix: str = "",
    seen_tool_args: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Translate standard ACP `session/update` notifications into Modot 6-primitive `ir_*` events."""
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    upd = params.get("update") if isinstance(params.get("update"), dict) else params
    utype = str(upd.get("sessionUpdate") or upd.get("type") or "").strip().lower()
    tool_cache = seen_tool_args if seen_tool_args is not None else {}

    if utype in {"agent_thought_chunk", "thought", "reasoning"}:
        content = upd.get("content")
        txt = content.get("text") if isinstance(content, dict) else (upd.get("text") or "")
        return [ir_thought(str(txt), delta=(utype == "agent_thought_chunk"))] if txt else []

    if utype in {"agent_message_chunk", "message", "text"}:
        content = upd.get("content")
        txt = content.get("text") if isinstance(content, dict) else (upd.get("text") or "")
        mid = str(upd.get("messageId") or upd.get("message_id") or upd.get("itemId") or "").strip()
        if txt:
            return [ir_message(
                str(txt),
                delta=True,
                message_id=mid,
                mode="delta",
                completed=False if mid else None,
                stage=utype,
            )]
        return []

    if utype in {"tool_call", "tool_call_update"}:
        tid = str(upd.get("toolCallId") or upd.get("id") or "").strip()
        meta = upd.get("_meta") if isinstance(upd.get("_meta"), dict) else {}
        raw_in = upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else (
            upd.get("args") if isinstance(upd.get("args"), dict) else None
        )
        tname = str(upd.get("name") or meta.get("codebuddy.ai/toolName") or "").strip()
        if tid:
            prev = tool_cache.setdefault(tid, {})
            if tname:
                prev["tool"] = tname
            if raw_in:
                prev["args"] = raw_in
            if upd.get("title"):
                prev["title"] = str(upd["title"])
            tname = tname or prev.get("tool") or "tool"
            raw_in = raw_in or prev.get("args")

        raw_status = str(upd.get("status") or "").strip().lower()
        if not raw_status:
            return []
        if raw_status in {"completed", "done", "success"}:
            st_state, ok_flag = "completed", True
        elif raw_status in {"failed", "error", "cancelled", "denied"}:
            st_state, ok_flag = "failed", False
        else:
            st_state, ok_flag = "running", True

        detail = ""
        raw_out = upd.get("rawOutput")
        if isinstance(raw_out, dict) and isinstance(raw_out.get("text"), str):
            detail = raw_out["text"][:4000]
        elif isinstance(raw_out, (dict, list)):
            detail = json.dumps(raw_out, ensure_ascii=False)[:4000]
        elif isinstance(raw_out, str):
            detail = raw_out[:4000]
        elif isinstance(upd.get("content"), list):
            parts: list[str] = []
            for blk in upd["content"]:
                if isinstance(blk, dict):
                    inner = blk.get("content") if isinstance(blk.get("content"), dict) else blk
                    if isinstance(inner.get("text"), str):
                        parts.append(inner["text"])
            if parts:
                detail = "\n".join(parts)[:4000]
        if not detail and raw_in:
            detail = json.dumps(raw_in, ensure_ascii=False)[:1500]

        eff_title = _human_tool_title(tname or "tool", raw_in if isinstance(raw_in, dict) else None, prefix=prefix)
        return [ir_step(
            eff_title,
            kind=_classify_tool_kind(tname or str(upd.get("kind") or "tool")),
            state=st_state,
            detail=detail,
            step_id=tid,
            ok=ok_flag,
            tool=tname or "tool",
            args=raw_in if isinstance(raw_in, dict) else None,
        )]

    if utype in {"usage", "usage_update"}:
        used = int(upd.get("used") or upd.get("inputTokens") or 0)
        size = int(upd.get("size") or 0)
        if used > 0 or upd.get("outputTokens"):
            return [ir_usage(
                input_tokens=used,
                output_tokens=int(upd.get("outputTokens") or 0),
                cached_tokens=int(upd.get("cachedInputTokens") or upd.get("cachedReadTokens") or 0),
                reasoning_tokens=int(upd.get("reasoningTokens") or upd.get("thoughtTokens") or 0),
                context_window=size,
                is_step_snapshot=True,
            )]
    return []


def _resolve_worktree_common_git_dir(cwd: str | Path) -> Path | None:
    if not cwd:
        return None
    try:
        git_ptr = Path(cwd) / ".git"
        if git_ptr.is_file():
            raw_ptr = git_ptr.read_text(encoding="utf-8", errors="replace").strip()
            if raw_ptr.lower().startswith("gitdir:"):
                gd_raw = raw_ptr.split(":", 1)[1].strip()
                gd_path = Path(gd_raw) if Path(gd_raw).is_absolute() else (Path(cwd) / gd_raw)
                gd_resolved = gd_path.resolve()
                common_git = gd_resolved.parent.parent if gd_resolved.parent.name == "worktrees" else gd_resolved
                if common_git.is_dir():
                    return common_git
    except OSError:
        pass
    return None


class AcpEngineAdapter(CliEngineAdapter):
    """Universal ACP-First Engine Adapter driven by declarative `AcpEngineSpec` with automatic legacy CLI fallback."""

    ACP_SPEC: AcpEngineSpec = AcpEngineSpec()
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="acp",
        supports_acp=True,
        acp_fallback_to_legacy=True,
        supports_acp_approval_turn=True,
        acp_turn_permission_modes=("ask",),
        prompt_delivery_style="acp",
    )

    @property
    def acp_spec(self) -> AcpEngineSpec:
        return self.ACP_SPEC

    def acp_step_prefix(self) -> str:
        return self.ACP_SPEC.step_title_prefix or f"{self.engine_id} · "

    def is_acp_disabled(self) -> bool:
        if os.environ.get("MODOT_CLI_ACP_DISABLED") == "1":
            return True
        env_key = self.ACP_SPEC.disable_env_var
        return bool(env_key and os.environ.get(env_key) == "1")

    def should_use_acp_turn(
        self,
        *,
        permission_mode: str = "workspace",
        conversation_id: str = "",
        run_id: str = "",
    ) -> bool:
        caps = self.capabilities
        if not (caps.supports_acp and caps.supports_acp_approval_turn and self.ACP_SPEC.supports_approval_turn):
            return False
        if self.is_acp_disabled():
            return False
        if not (conversation_id and run_id):
            return False
        pm = str(permission_mode or "workspace").strip().lower()
        modes = caps.acp_turn_permission_modes
        return ("*" in modes) or (pm in modes)

    def build_acp_command(
        self,
        exe_path: str,
        *,
        cwd: str = "",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
        temp_files: list[Path] | None = None,
        cleanup_hooks: list[Callable[[], None]] | None = None,
        extra_read_dirs: list[str] | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Build ACP stdio launch argv and optional `session/new` mcpServers purely from `self.ACP_SPEC`."""
        spec = self.ACP_SPEC
        argv = [exe_path, *spec.acp_args]
        mcp_servers_param: list[dict[str, Any]] = []

        if mcp_bridge_cmd:
            mode = spec.mcp_injection_mode
            if mode == "workspace_overlay" and cwd:
                hook = self.prepare_workspace_mcp(cwd, mcp_bridge_cmd, mcp_bridge_env)
                if hook is not None and cleanup_hooks is not None:
                    cleanup_hooks.append(hook)
            elif mode == "temp_mcp_config":
                mcp_cfg = {
                    "mcpServers": {
                        "modot": {
                            "command": mcp_bridge_cmd[0],
                            "args": list(mcp_bridge_cmd[1:]),
                            "env": dict(mcp_bridge_env or {}),
                        }
                    }
                }
                tf = Path(tempfile.gettempdir()) / f"{spec.mcp_temp_file_prefix}{uuid.uuid4().hex[:12]}.json"
                tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
                if temp_files is not None:
                    temp_files.append(tf)
                argv.extend(["--mcp-config", str(tf), "--strict-mcp-config"])
                if spec.mcp_allowed_tools_arg:
                    argv.extend(["--allowedTools", spec.mcp_allowed_tools_arg])
            elif mode == "session_params":
                mcp_servers_param.append({
                    "name": "modot",
                    "command": mcp_bridge_cmd[0],
                    "args": list(mcp_bridge_cmd[1:]),
                    "env": [{"name": k, "value": v} for k, v in (mcp_bridge_env or {}).items()],
                })

        if spec.add_worktree_common_git_dir and spec.add_dir_flag and cwd:
            common_git = _resolve_worktree_common_git_dir(cwd)
            if common_git is not None:
                argv.extend([spec.add_dir_flag, str(common_git)])

        if spec.add_dir_flag:
            for extra_d in (extra_read_dirs or ()):
                try:
                    ed_path = Path(extra_d).resolve()
                    if ed_path.is_dir():
                        argv.extend([spec.add_dir_flag, str(ed_path)])
                except OSError:
                    pass

        return _wrap_windows_argv(argv), mcp_servers_param

    def acp_list_sessions_argv(self, exe_path: str) -> list[str]:
        spec = self.ACP_SPEC
        args = spec.list_sessions_args or spec.acp_args
        return _wrap_windows_argv([exe_path, *args])

    def list_acp_sessions(
        self,
        exe_path: str,
        *,
        cwd: str = "",
        limit: int = 40,
        timeout: float = 4.5,
        kill_fn: Callable[[subprocess.Popen], None] | None = None,
    ) -> list[dict[str, Any]] | None:
        if not exe_path or not self.ACP_SPEC.supports_session_list or self.is_acp_disabled():
            return None
        return acp_list_sessions(
            self.acp_list_sessions_argv(exe_path),
            engine_id=self.engine_id,
            source_tag=self.ACP_SPEC.list_sessions_source_tag,
            cwd=cwd,
            limit=limit,
            timeout=timeout,
            env=ensure_subprocess_env(exe_path),
            kill_fn=kill_fn,
        )

    def run_acp_turn(
        self,
        *,
        exe: str,
        prompt: str,
        cwd: str,
        conversation_id: str,
        run_id: str,
        model: str = "",
        resume_session_id: str = "",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
        extra_read_dirs: list[str] | None = None,
        state: Any,
        should_stop: Callable[[], bool] | None = None,
        started_at: float,
        idle_limit: float,
        wait_limit: float,
        wall_limit: float,
    ) -> dict[str, Any] | None:
        from .acp_turn import run_acp_approval_turn

        return run_acp_approval_turn(
            engine_id=self.engine_id,
            exe=exe,
            prompt=prompt,
            cwd=cwd,
            conversation_id=conversation_id,
            run_id=run_id,
            model=model,
            resume_session_id=resume_session_id,
            mcp_bridge_cmd=mcp_bridge_cmd,
            mcp_bridge_env=mcp_bridge_env,
            extra_read_dirs=extra_read_dirs,
            state=state,
            should_stop=should_stop,
            started_at=started_at,
            idle_limit=idle_limit,
            wait_limit=wait_limit,
            wall_limit=wall_limit,
            adapter=self,
        )

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        if obj.get("jsonrpc") == "2.0" and obj.get("method") == "session/update":
            tool_cache = getattr(self, "_acp_seen_tool_args", None)
            if not isinstance(tool_cache, dict):
                tool_cache = {}
                self._acp_seen_tool_args = tool_cache
            return translate_acp_update_to_ir(obj, prefix=self.acp_step_prefix(), seen_tool_args=tool_cache)
        return self._parse_legacy_json(obj)

    def _parse_legacy_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        return super()._parse_json(obj)
