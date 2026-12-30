#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Anthropic Claude Code CLI 薄适配器（`claude -p --output-format stream-json --verbose --include-partial-messages`）。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import uuid
from typing import Any, Callable

from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _ce_attr, _classify_tool_kind,
    _human_tool_title, _run_quick_cmd, _wrap_windows_argv, failure_rule,
    ir_attention, ir_message, ir_session, ir_step, ir_thought, ir_usage,
)

_CLAUDE_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


class ClaudeAdapter(CliEngineAdapter):
    """Anthropic 官方 Claude Code CLI（支持流式思考、--effort、--strict-mcp-config、--resume 与常驻暖池）。"""

    engine_id = "claude"
    ALIASES: tuple[str, ...] = ("claude-code", "claudecode")
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="stream_json",
        supports_acp=False,
        warm_pool_kind="stream_json",
        warm_pool_env_prefix="MODOT_CLAUDE_WARM",
        warm_pool_mcp_fingerprint=True,
        supports_quota_probe=False,
        supports_account_switch=True,
        prompt_delivery_style="stream_json",
        terminal_event_style="stream_json_result",
        supports_permission_mode_sync=True,
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 2, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "claude_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+claude(?:\s+code)?\s+(?:cli\s+)?version\b",
            r"\bunknown\s+option\s+['\"`]?(?:--include-partial-messages|--strict-mcp-config|--effort)['\"`]?",
            r"\bclaude\s+code\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Claude Code CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "claude_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bauthentication_error\b",
            r"\binvalid\s+(?:x-api-key|api[\s_-]?key)\b",
            r"\boauth\s+token\s+has\s+expired\b",
            r"\bclaude\s+auth\s+login\b|\bplease\s+run\s+/login\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|authentication|invalid)",
            reason="Claude Code 登录态或 Anthropic API Key 已失效，请重新登录",
        ),
        failure_rule(
            "claude_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bcredit\s+balance\s+is\s+too\s+low\b",
            r"\bbilling_error\b|\bspending\s+limit\b|\busage\s+limit\s+reached\b",
            reason="Claude Code 账户余额或套餐额度已用尽",
        ),
        failure_rule(
            "claude_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bfatal\s+error:\s*ineffective\s+mark-compacts\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Claude Code CLI 进程发生崩溃或内存耗尽",
        ),
        failure_rule(
            "claude_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\brate_limit_error\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\bexceed(?:ed)?\s+the\s+rate\s+limit\b|\btoo\s+many\s+requests\b",
            reason="Anthropic 上游触发速率限制（429 / rate_limit_error）",
        ),
        failure_rule(
            "claude_transient",
            FailureCategory.TRANSIENT,
            r"\boverloaded_error\b|\bapi_error\b",
            r"(?:^|\b)(?:http[/\s]*)?(?:50[234]|529)\b",
            r"\beconnreset\b|\bunexpected\s+eof\b|\bservice\s+unavailable\b",
            reason="Anthropic 上游过载或网络连接瞬态波动",
        ),
    )

    def __init__(self) -> None:
        self._streamed_thinking = False
        self._streamed_text = False
        self._current_message_id = ""

    def build_command(
        self,
        exe_path: str,
        *,
        prompt: str,
        cwd: str,
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        resume_session_id: str = "",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
        temp_files: list[Path] | None = None,
        cleanup_hooks: list[Callable[[], None]] | None = None,
        extra_read_dirs: list[str] | None = None,
    ) -> tuple[list[str], str | None]:
        self._streamed_thinking = False
        self._streamed_text = False
        self._current_message_id = ""
        argv = [exe_path, "--print", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _CLAUDE_VALID_EFFORTS:
            argv.extend(["--effort", ef_clean])

        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--permission-mode", "plan"])
        elif pm == "ask":
            argv.extend(["--permission-mode", "default"])
        elif pm in {"workspace", "auto"}:
            argv.extend(["--permission-mode", "auto"])
        elif pm == "full":
            argv.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])

        if mcp_bridge_cmd:
            mcp_cfg = {
                "mcpServers": {
                    "modot": {
                        "command": mcp_bridge_cmd[0],
                        "args": list(mcp_bridge_cmd[1:]),
                        "env": dict(mcp_bridge_env or {}),
                    }
                }
            }
            tf = Path(tempfile.gettempdir()) / f"modot-claude-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            if temp_files is not None:
                temp_files.append(tf)
            argv.extend(["--mcp-config", str(tf), "--strict-mcp-config"])
            if pm != "full":
                argv.extend(["--allowedTools", "mcp__modot__*"])

        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass

        # 通过 stdin 传 prompt，避免 Windows cmd.exe 包装 claude.cmd 在换行处截断
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "system":
            return events
        if etype == "stream_event" and isinstance(obj.get("event"), dict):
            se = obj["event"]
            se_type = str(se.get("type") or "").lower()
            if se_type == "message_start":
                se_msg = se.get("message") if isinstance(se.get("message"), dict) else {}
                mid = str(se_msg.get("id") or obj.get("message_id") or obj.get("messageId") or "").strip()
                if mid:
                    self._current_message_id = mid
                return events
            if se_type == "message_stop":
                mid = str(se.get("message_id") or obj.get("message_id") or self._current_message_id or "").strip()
                if mid:
                    events.append(ir_message("", delta=False, message_id=mid, mode="final", completed=True, stage="message_stop"))
                self._current_message_id = ""
                return events
            if se_type == "content_block_delta" and isinstance(se.get("delta"), dict):
                delta_obj = se["delta"]
                d_type = str(delta_obj.get("type") or "").lower()
                if d_type == "thinking_delta" and delta_obj.get("thinking"):
                    self._streamed_thinking = True
                    events.append(ir_thought(str(delta_obj["thinking"]), delta=True))
                elif d_type == "text_delta" and delta_obj.get("text"):
                    self._streamed_text = True
                    mid = str(se.get("message_id") or obj.get("message_id") or self._current_message_id or "").strip()
                    seq_v = se.get("seq") if se.get("seq") is not None else obj.get("seq")
                    events.append(ir_message(
                        str(delta_obj["text"]),
                        delta=True,
                        message_id=mid,
                        mode="delta",
                        completed=False,
                        stage="stream_delta",
                        seq=seq_v,
                    ))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            msg_obj = obj["message"]
            mid = str(msg_obj.get("id") or obj.get("message_id") or obj.get("messageId") or self._current_message_id or "").strip()
            sub_low = str(obj.get("subtype") or "").strip().lower()
            mode_hint = str(obj.get("mode") or "").strip().lower()
            is_snap = bool(obj.get("partial") is True or sub_low in {"partial", "snapshot"} or mode_hint == "snapshot")
            msg_mode = "snapshot" if is_snap else "final"
            msg_completed = not is_snap
            seq_v = obj.get("seq")
            content = msg_obj.get("content")
            if isinstance(content, list):
                # 一帧只发一次消息快照，保留首个文本块相对工具和思考的位置。
                text_parts: list[str] = []
                text_pos = 0
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking"):
                        if not self._streamed_thinking:
                            events.append(ir_thought(str(blk["thinking"])))
                    elif bt == "text" and blk.get("text"):
                        if not text_parts:
                            text_pos = len(events)
                        text_parts.append(str(blk["text"]))
                    elif bt == "tool_use":
                        self._current_message_id = ""
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="Claude · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(blk.get("input") or "", ensure_ascii=False)[:1200],
                            step_id=str(blk.get("id") or ""),
                            tool=tname,
                            args=inp,
                        ))
                if text_parts:
                    events.insert(text_pos, ir_message(
                        "".join(text_parts), delta=False, message_id=mid, mode=msg_mode,
                        completed=msg_completed, stage="assistant", seq=seq_v,
                    ))
                if events:
                    return events
        if etype == "user" and isinstance(obj.get("message"), dict):
            self._streamed_thinking = False
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "Claude · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
                if events:
                    return events
        if etype == "result":
            txt = obj.get("result") or obj.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False, mode="final", completed=True, stage="turn_result"))
            if obj.get("is_error"):
                events.append(ir_attention(str(obj.get("error") or txt or "Claude Code 执行失败")))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else None
            mu_entry: dict[str, Any] = {}
            mu_model = ""
            if model_usage:
                for mk, mv in model_usage.items():
                    if isinstance(mv, dict):
                        mu_model = str(mk)
                        mu_entry = mv
                        break
            if usage or mu_entry:
                in_tok = int((usage or {}).get("input_tokens") or mu_entry.get("inputTokens") or 0)
                cache_create = int((usage or {}).get("cache_creation_input_tokens") or mu_entry.get("cacheCreationInputTokens") or 0)
                cache_read = int((usage or {}).get("cache_read_input_tokens") or mu_entry.get("cacheReadInputTokens") or 0)
                out_tok = int((usage or {}).get("output_tokens") or mu_entry.get("outputTokens") or 0)
                ctx_win = int(mu_entry.get("contextWindow") or mu_entry.get("context_window") or 0)
                max_out = int(mu_entry.get("maxOutputTokens") or mu_entry.get("max_output_tokens") or 0)
                events.append(ir_usage(
                    input_tokens=in_tok + cache_create,
                    output_tokens=out_tok,
                    cached_tokens=cache_read,
                    context_window=ctx_win,
                    max_output_tokens=max_out,
                    model_id=mu_model or str(obj.get("model") or ""),
                    prompt_includes_cached=False,
                    is_cumulative=True,
                ))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "Claude Code 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Claude · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "auth", "logout"]
        return [exe_path, "auth", "login"]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "auth", "status"]), exe_path=exe_path, timeout=8.0)
        text = (out or err or "").strip()
        low = text.lower()
        if rc == 0 and text:
            if "not logged in" in low or "logged out" in low or "unauthenticated" in low:
                return {"authenticated": False, "source": "claude_auth_status", "detail": text[:200]}
            return {"authenticated": True, "source": "claude_auth_status", "detail": text[:200]}
        if rc in (1, 2) and any(k in low for k in ("not logged", "login", "auth", "unauthenticated")):
            return {"authenticated": False, "source": "claude_auth_status", "detail": text[:200] or "尚未登录"}
        return None

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        m = str(model or "").strip().lower()
        if any(k in m for k in ("1m", "5-6", "5.6", "5-5", "5.5", "4-6", "4.6")):
            return 1_000_000, "known_model"
        return 200_000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        """读取 ~/.claude/settings.json 的非敏感默认模型与默认思考档提示（绝不触碰任何凭据文件）。"""
        cfg_model = ""
        cfg_effort = ""
        sfile = Path.home() / ".claude" / "settings.json"
        if sfile.is_file():
            try:
                raw = json.loads(sfile.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict):
                    cfg_model = str(raw.get("model") or "").strip()
                    cfg_effort = str(raw.get("effortLevel") or "").strip().lower()
            except (OSError, ValueError):
                pass
        out = [dict(m) for m in _DEFAULT_MODELS["claude"]]
        if out and out[0]["id"] == "":
            if cfg_model:
                out[0]["label"] = f"跟随 Claude Code 默认（{cfg_model}）"
            if cfg_effort in _CLAUDE_VALID_EFFORTS:
                out[0]["defaultEffort"] = cfg_effort
        if cfg_model and not any(m["id"] == cfg_model for m in out):
            out.insert(1, {"id": cfg_model, "label": cfg_model})
        return out

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        proj_root = Path.home() / ".claude" / "projects"
        if not proj_root.is_dir():
            return []
        files = sorted(proj_root.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
        rows: list[dict[str, Any]] = []
        for jf in files[: max(limit * 2, 60)]:
            sid = jf.stem.strip()
            if not sid or sid.startswith("agent-"):
                continue
            rows.append({
                "id": sid,
                "engine": "claude",
                "title": f"Claude · {sid[:12]}",
                "cwd": cwd or "",
                "updatedAt": jf.stat().st_mtime,
                "source": "claude_projects_jsonl",
            })
            if len(rows) >= limit:
                break
        return rows
