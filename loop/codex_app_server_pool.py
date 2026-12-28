#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenAI Codex 官方 `codex app-server --stdio` 会话级常驻 JSON-RPC 暖进程池。

设计边界：
    1. 100% 走官方 `codex app-server --stdio` JSON-RPC 2.0 协议，绝不触碰任何 OAuth/Keyring 凭据。
    2. 仅通过 `-c mcp_servers.modot.*` 内联挂载本次 Modot Local MCP，绝不改写用户 `~/.codex/config.toml`。
    3. 支持跨轮常驻复用（零 MCP 重复拉起）、实时流式正文与思考 delta、实时 tokenUsage / modelContextWindow、
       以及原生 `turn/interrupt` 中途打断；若握手或 `thread/resume` 异常则自动回退 `codex exec`。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
from typing import Any, Iterator

from . import cli_engines as CE
from .cli_warm_pool import (
    _DEFAULT_IDLE_TTL_SEC,
    _DEFAULT_REAP_INTERVAL_SEC,
    _HEARTBEAT_INTERVAL_SEC,
    _STDOUT_QUEUE_MAXSIZE,
    _WarmAbortedError,
    _WarmNotWritten,
    _WarmSlotReservation,
    _WinProcessJob,
    _attach_win_job,
    _reap_process_tree,
    _snapshot_win_descendants,
    process_ram_mb,
    register_pool,
)
from .core_runtime import mcp_server_command, tool_python

_DEFAULT_CODEX_MAX_SESSIONS = 3
_RPC_INIT_TIMEOUT_SEC = 12.0
_RPC_THREAD_TIMEOUT_SEC = 15.0
_INTERRUPT_GRACE_SEC = 1.2

_SANDBOX_MAP = {
    "readonly": "read-only",
    "ask": "workspace-write",
    "workspace": "workspace-write",
    "auto": "workspace-write",
    "full": "danger-full-access",
}


def build_codex_app_server_command(
    exe_path: str,
    *,
    mcp_bridge_cmd: list[str] | None = None,
    mcp_bridge_env: dict[str, str] | None = None,
) -> list[str]:
    """构造官方 `codex app-server --stdio` 启动参数（仅内联注入 Modot MCP，不改用户配置）。"""
    argv = [exe_path, "app-server", "--stdio"]
    if mcp_bridge_cmd:
        argv.extend(["-c", f"mcp_servers.modot.command={CE._toml_str(mcp_bridge_cmd[0])}"])
        args_toml = "[" + ", ".join(CE._toml_str(a) for a in mcp_bridge_cmd[1:]) + "]"
        argv.extend(["-c", f"mcp_servers.modot.args={args_toml}"])
        argv.extend(["-c", 'mcp_servers.modot.default_tools_approval_mode="approve"'])
        if mcp_bridge_env:
            for ek, ev in mcp_bridge_env.items():
                argv.extend(["-c", f"mcp_servers.modot.env.{ek}={CE._toml_str(ev)}"])
    return CE._wrap_windows_argv(argv)


def _normalize_thread_item(item: dict[str, Any]) -> dict[str, Any] | None:
    """将 app-server v2 camelCase ThreadItem 映射为 CodexAdapter 兼容的 snake_case item。"""
    if not isinstance(item, dict):
        return None
    raw_type = str(item.get("type") or "").strip()
    item_id = str(item.get("id") or "")
    if raw_type in {"userMessage", "hookPrompt"}:
        return None
    if raw_type == "agentMessage":
        return {"type": "agent_message", "id": item_id, "text": str(item.get("text") or "")}
    if raw_type == "reasoning":
        summary = item.get("summary")
        content = item.get("content")
        parts: list[str] = []
        for src in (summary, content):
            if isinstance(src, list):
                for x in src:
                    if isinstance(x, dict):
                        t = x.get("text") or x.get("summary") or ""
                        if t:
                            parts.append(str(t))
                    elif x:
                        parts.append(str(x))
            elif isinstance(src, str) and src.strip():
                parts.append(src.strip())
        return {"type": "reasoning", "id": item_id, "text": "\n\n".join(parts)}
    if raw_type == "commandExecution":
        return {
            "type": "command_execution",
            "id": item_id,
            "command": str(item.get("command") or ""),
            "exit_code": item.get("exitCode"),
            "aggregated_output": str(item.get("aggregatedOutput") or ""),
            "status": item.get("status"),
        }
    if raw_type == "fileChange":
        return {
            "type": "file_change",
            "id": item_id,
            "changes": item.get("changes") or [],
            "status": item.get("status"),
        }
    if raw_type == "mcpToolCall":
        return {
            "type": "mcp_tool_call",
            "id": item_id,
            "server": str(item.get("server") or ""),
            "tool": str(item.get("tool") or ""),
            "arguments": item.get("arguments"),
            "result": item.get("result"),
            "error": item.get("error"),
            "status": item.get("status"),
        }
    if raw_type == "webSearch":
        return {
            "type": "web_search",
            "id": item_id,
            "query": str(item.get("query") or ""),
            "results": item.get("results"),
        }
    if raw_type == "contextCompaction":
        return {"type": "context_compaction", "id": item_id}
    if raw_type == "plan":
        return {"type": "reasoning", "id": item_id, "text": str(item.get("text") or "")}
    if raw_type:
        return {"type": raw_type, "id": item_id, **{k: v for k, v in item.items() if k not in {"type", "id"}}}
    return None


def _translate_usage_payload(token_usage: dict[str, Any]) -> dict[str, Any]:
    last = token_usage.get("last") if isinstance(token_usage.get("last"), dict) else {}
    total = token_usage.get("total") if isinstance(token_usage.get("total"), dict) else {}
    src = last if (last.get("inputTokens") or last.get("totalTokens")) else total
    return {
        "input_tokens": int(src.get("inputTokens") or 0),
        "cached_input_tokens": int(src.get("cachedInputTokens") or 0),
        "output_tokens": int(src.get("outputTokens") or 0),
        "reasoning_tokens": int(src.get("reasoningOutputTokens") or 0),
        "model_context_window": int(token_usage.get("modelContextWindow") or 0),
    }


def translate_app_server_notification(
    msg: dict[str, Any],
    *,
    last_usage: dict[str, Any],
    streamed_reasoning: set[str],
) -> tuple[list[str], bool, bool]:
    """将 app-server 通知转为 CodexAdapter 兼容 NDJSON 行，返回 (lines, is_terminal, is_error)。"""
    method = str(msg.get("method") or "").strip()
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    lines: list[str] = []

    if method == "turn/started":
        lines.append(json.dumps({"type": "turn.started"}, ensure_ascii=False))
        return lines, False, False

    if method == "item/agentMessage/delta":
        delta = str(params.get("delta") or "")
        if delta:
            lines.append(
                json.dumps(
                    {
                        "type": "item.delta",
                        "item_type": "agent_message",
                        "item_id": str(params.get("itemId") or ""),
                        "delta": delta,
                    },
                    ensure_ascii=False,
                )
            )
        return lines, False, False

    if method == "item/reasoning/summaryPartAdded":
        item_id = str(params.get("itemId") or "")
        part_idx = int(params.get("summaryIndex") or 0)
        if part_idx > 0 and item_id and item_id in streamed_reasoning:
            lines.append(
                json.dumps(
                    {
                        "type": "item.delta",
                        "item_type": "reasoning",
                        "item_id": item_id,
                        "delta": "\n\n",
                    },
                    ensure_ascii=False,
                )
            )
        return lines, False, False

    if method in {"item/reasoning/summaryTextDelta", "item/reasoning/textDelta"}:
        delta = str(params.get("delta") or "")
        item_id = str(params.get("itemId") or "")
        if delta:
            if item_id:
                streamed_reasoning.add(item_id)
            lines.append(
                json.dumps(
                    {
                        "type": "item.delta",
                        "item_type": "reasoning",
                        "item_id": item_id,
                        "delta": delta,
                    },
                    ensure_ascii=False,
                )
            )
        return lines, False, False

    if method in {"item/started", "item/completed"}:
        raw_item = params.get("item") if isinstance(params.get("item"), dict) else {}
        norm = _normalize_thread_item(raw_item)
        if norm is not None:
            # 若 reasoning 已通过 delta 流式输出，跳过 completed 时重复输出整段思考
            if (
                method == "item/completed"
                and norm.get("type") == "reasoning"
                and norm.get("id")
                and str(norm["id"]) in streamed_reasoning
            ):
                return lines, False, False
            ev_type = "item.started" if method == "item/started" else "item.completed"
            lines.append(json.dumps({"type": ev_type, "item": norm}, ensure_ascii=False))
        return lines, False, False

    if method == "thread/tokenUsage/updated":
        tu = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
        if tu:
            parsed = _translate_usage_payload(tu)
            last_usage.clear()
            last_usage.update(parsed)
            lines.append(json.dumps({"type": "usage.updated", **parsed}, ensure_ascii=False))
        return lines, False, False

    if method == "turn/completed":
        turn_obj = params.get("turn") if isinstance(params.get("turn"), dict) else {}
        status = str(turn_obj.get("status") or "completed").strip().lower()
        if status == "completed":
            lines.append(
                json.dumps(
                    {
                        "type": "turn.completed",
                        "usage": dict(last_usage),
                        "model_context_window": int(last_usage.get("model_context_window") or 0),
                    },
                    ensure_ascii=False,
                )
            )
            return lines, True, False
        err_obj = turn_obj.get("error") if isinstance(turn_obj.get("error"), dict) else {}
        if status == "interrupted":
            err_msg = str(err_obj.get("message") or "Codex 本轮已中断")
        else:
            err_msg = str(err_obj.get("message") or f"Codex 本轮执行失败 ({status})")
        lines.append(json.dumps({"type": "turn.failed", "error": {"message": err_msg}}, ensure_ascii=False))
        return lines, True, True

    if method == "error":
        err = params.get("error") if isinstance(params.get("error"), dict) else params
        emsg = str(err.get("message") or params.get("message") or "")
        if emsg:
            lines.append(json.dumps({"type": "error", "message": emsg}, ensure_ascii=False))
        return lines, False, False

    return lines, False, False


class CodexAppServerSession:
    """单个会话绑定的 `codex app-server --stdio` 常驻进程与 JSON-RPC 通道。"""

    def __init__(
        self,
        *,
        conversation_id: str,
        fingerprint: tuple[Any, ...],
        cwd: str,
        model: str,
        permission_mode: str,
        proc: subprocess.Popen,
        warm_mcp_token: str,
        thread_id: str = "",
        abort_event: threading.Event | None = None,
        win_job: _WinProcessJob | None = None,
    ) -> None:
        self.conversation_id = conversation_id
        self.fingerprint = fingerprint
        self.cwd = cwd
        self.model = model
        self.permission_mode = permission_mode
        self.current_run_id = ""
        self.proc = proc
        self._win_job = win_job if win_job is not None else _attach_win_job(proc)
        self.warm_mcp_token = warm_mcp_token
        self.external_session_id = str(thread_id or "")
        self.active_turn_id = ""
        self._next_rpc_id = 1
        self._write_lock = threading.Lock()
        now = time.monotonic()
        self.created_at = now
        self.last_active_at = now
        self.turns_served = 0
        self.busy = False
        self.closed = False
        self._close_lock = threading.Lock()
        self.abort_event = abort_event if abort_event is not None else threading.Event()
        self.msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=_STDOUT_QUEUE_MAXSIZE)
        self.stderr_tail: list[str] = []
        self._t_out = threading.Thread(
            target=self._pump_stdout,
            name=f"codex-app-out-{conversation_id[:16]}",
            daemon=True,
        )
        self._t_err = threading.Thread(
            target=self._pump_stderr,
            name=f"codex-app-err-{conversation_id[:16]}",
            daemon=True,
        )
        self._t_out.start()
        self._t_err.start()

    def _pump_stdout(self) -> None:
        try:
            if self.proc.stdout is not None:
                for raw in self.proc.stdout:
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    while not self.closed:
                        try:
                            self.msg_queue.put(obj, timeout=0.25)
                            break
                        except queue.Full:
                            continue
                    if self.closed:
                        break
        except Exception:
            pass
        finally:
            try:
                self.msg_queue.put_nowait(None)
            except queue.Full:
                try:
                    self.msg_queue.get_nowait()
                    self.msg_queue.put_nowait(None)
                except Exception:
                    pass

    def _pump_stderr(self) -> None:
        try:
            if self.proc.stderr is not None:
                for raw in self.proc.stderr:
                    s = raw.rstrip("\r\n")
                    if s:
                        self.stderr_tail.append(s)
                        if len(self.stderr_tail) > 120:
                            del self.stderr_tail[:40]
        except Exception:
            pass

    def is_alive(self) -> bool:
        return (not self.closed) and (self.proc.poll() is None)

    def send_rpc(self, method: str, params: dict[str, Any] | None = None, *, is_notification: bool = False) -> int:
        with self._write_lock:
            if self.closed or self.proc.stdin is None or self.proc.poll() is not None:
                raise _WarmNotWritten("codex app-server stdin closed")
            req_id = 0
            body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                body["params"] = params
            if not is_notification:
                req_id = self._next_rpc_id
                self._next_rpc_id += 1
                body["id"] = req_id
            self.proc.stdin.write(json.dumps(body, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            return req_id

    def send_response(self, req_id: Any, *, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> None:
        with self._write_lock:
            if self.closed or self.proc.stdin is None or self.proc.poll() is not None:
                return
            body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
            if error is not None:
                body["error"] = error
            else:
                body["result"] = result if result is not None else {}
            self.proc.stdin.write(json.dumps(body, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def handle_server_request(self, msg: dict[str, Any]) -> None:
        """响应 Codex app-server 服务端反向审批请求：`ask` 档真实桥接到 Modot 审批卡，其余档位按策略直答防卡死。"""
        req_id = msg.get("id")
        method = str(msg.get("method") or "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if req_id is None:
            return
        pm = self.permission_mode
        v2_methods = {
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "item/permissions/requestApproval",
        }
        legacy_methods = {"execCommandApproval", "applyPatchApproval"}

        if method in v2_methods or method in legacy_methods:
            if pm == "ask" and self.conversation_id and self.current_run_id:
                from .engines.approval_bridge import request_cli_tool_approval

                is_cmd = method in {"item/commandExecution/requestApproval", "execCommandApproval"}
                is_file = method in {"item/fileChange/requestApproval", "applyPatchApproval"}
                tool_kind = "command" if is_cmd else ("file_change" if is_file else "tool")
                tool_name = "commandExecution" if is_cmd else ("fileChange" if is_file else "permissions")
                raw_cmd = params.get("command")
                if isinstance(raw_cmd, list):
                    cmd_str = " ".join(str(x) for x in raw_cmd)
                else:
                    cmd_str = str(raw_cmd or "")
                req_cwd = str(params.get("cwd") or self.cwd or "")
                req_path = str(params.get("grantRoot") or params.get("path") or "")
                req_reason = str(params.get("reason") or "")
                title = (
                    f"Codex · 运行终端命令" if is_cmd
                    else ("Codex · 修改工作区文件" if is_file else "Codex · 请求扩展权限")
                )
                decision, granted_session = request_cli_tool_approval(
                    conversation_id=self.conversation_id,
                    run_id=self.current_run_id,
                    engine_id="codex",
                    tool_kind=tool_kind,
                    tool_name=tool_name,
                    title=title,
                    command=cmd_str,
                    path=req_path,
                    cwd=req_cwd,
                    reason=req_reason,
                    should_stop=lambda: self.abort_event.is_set(),
                )
                if method in v2_methods:
                    avail = params.get("availableDecisions") if isinstance(params.get("availableDecisions"), list) else []
                    if decision == "allow":
                        if granted_session and (not avail or "acceptForSession" in avail):
                            v2_dec = "acceptForSession"
                        else:
                            v2_dec = "accept"
                    elif decision == "cancel":
                        v2_dec = "cancel" if (not avail or "cancel" in avail) else "decline"
                    else:
                        v2_dec = "decline"
                    self.send_response(req_id, result={"decision": v2_dec})
                else:
                    self.send_response(req_id, result={"decision": "approved" if decision == "allow" else "denied"})
                return

            allow = pm in {"full", "workspace", "auto"}
            if method in v2_methods:
                self.send_response(req_id, result={"decision": "accept" if allow else "decline"})
            else:
                self.send_response(req_id, result={"decision": "approved" if allow else "denied"})
            return

        self.send_response(
            req_id,
            error={"code": -32601, "message": f"Modot headless client does not handle interactive request: {method}"},
        )

    def wait_response(self, req_id: int, *, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            if self.abort_event.is_set() or self.closed:
                raise _WarmAbortedError("codex app-server aborted")
            rem = max(0.05, min(0.15, deadline - time.monotonic()))
            try:
                msg = self.msg_queue.get(timeout=rem)
            except queue.Empty:
                if self.abort_event.is_set() or self.closed:
                    raise _WarmAbortedError("codex app-server aborted")
                if self.proc.poll() is not None:
                    raise RuntimeError(f"codex app-server exited ({self.proc.returncode})")
                continue
            if msg is None:
                if self.abort_event.is_set() or self.closed:
                    raise _WarmAbortedError("codex app-server aborted")
                raise RuntimeError("codex app-server EOF")
            if "method" in msg and "id" in msg:
                self.handle_server_request(msg)
                continue
            if msg.get("id") == req_id:
                return msg
        raise TimeoutError(f"codex app-server rpc timeout (id={req_id})")

    def drain_stale_messages(self) -> None:
        while True:
            try:
                item = self.msg_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self.msg_queue.put(None)
                break

    def try_interrupt_turn(self) -> bool:
        """向运行中的 Codex 线程发送官方 `turn/interrupt`，尝试无损保留暖进程。"""
        tid = self.external_session_id
        turn_id = self.active_turn_id
        if not (tid and turn_id and self.is_alive()):
            return False
        try:
            self.send_rpc("turn/interrupt", {"threadId": tid, "turnId": turn_id})
            return True
        except Exception:
            return False

    def close(self, *, graceful: bool = False) -> None:
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            self.abort_event.set()
            pre_desc = _snapshot_win_descendants(getattr(self.proc, "pid", None)) if self._win_job is None else []
            try:
                if graceful and self.proc.poll() is None and self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except OSError:
                        pass
                    try:
                        self.proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass
                # 即使 graceful=True 且父进程先行退出，也按进程组 / Windows Job 清理残留孙进程
                _reap_process_tree(self.proc, win_job=self._win_job, pre_exit_descendants=pre_desc)
                self._win_job = None
            finally:
                if self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except OSError:
                        pass
                self._t_out.join(timeout=0.3)
                self._t_err.join(timeout=0.2)
                if self.proc.stdout is not None and not self._t_out.is_alive():
                    try:
                        self.proc.stdout.close()
                    except OSError:
                        pass
                if self.proc.stderr is not None and not self._t_err.is_alive():
                    try:
                        self.proc.stderr.close()
                    except OSError:
                        pass
                if self.warm_mcp_token:
                    try:
                        CE.revoke_mcp_session_token(self.warm_mcp_token)
                    except Exception:
                        pass
                try:
                    while True:
                        self.msg_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.msg_queue.put_nowait(None)
                except queue.Full:
                    pass


class CodexAppServerPool:
    """宿主机进程级 Codex `app-server --stdio` 常驻暖进程池。"""

    engine_id = "codex"

    def __init__(
        self,
        *,
        ttl_sec: float | None = None,
        max_sessions: int | None = None,
        reap_interval_sec: float | None = None,
    ) -> None:
        self._ttl_override = ttl_sec
        self._max_override = max_sessions
        self._reap_interval = float(reap_interval_sec if reap_interval_sec is not None else _DEFAULT_REAP_INTERVAL_SEC)
        self._lock = threading.Lock()
        self._sessions: dict[str, CodexAppServerSession | _WarmSlotReservation] = {}
        self._conv_locks: dict[str, threading.Lock] = {}
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    @property
    def ttl_sec(self) -> float:
        if self._ttl_override is not None:
            return max(0.2, float(self._ttl_override))
        try:
            return max(5.0, float(os.environ.get("MODOT_CODEX_WARM_TTL_SEC") or _DEFAULT_IDLE_TTL_SEC))
        except ValueError:
            return _DEFAULT_IDLE_TTL_SEC

    @property
    def max_sessions(self) -> int:
        if self._max_override is not None:
            return max(1, int(self._max_override))
        try:
            return max(1, int(os.environ.get("MODOT_CODEX_WARM_MAX_SESSIONS") or _DEFAULT_CODEX_MAX_SESSIONS))
        except ValueError:
            return _DEFAULT_CODEX_MAX_SESSIONS

    def _conv_lock(self, conversation_id: str) -> threading.Lock:
        with self._lock:
            lk = self._conv_locks.get(conversation_id)
            if lk is None:
                lk = threading.Lock()
                self._conv_locks[conversation_id] = lk
            return lk

    def _ensure_reaper(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()
        t = threading.Thread(target=self._reaper_loop, name="codex-app-reaper", daemon=True)
        self._reaper_thread = t
        t.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(timeout=max(0.1, self._reap_interval)):
            try:
                self.reap_idle()
            except Exception:
                pass

    def reap_idle(self) -> int:
        now = time.monotonic()
        ttl = self.ttl_sec
        to_close: list[CodexAppServerSession] = []
        with self._lock:
            for cid, sess in list(self._sessions.items()):
                if sess.busy:
                    continue
                if (not sess.is_alive()) or ((now - sess.last_active_at) >= ttl):
                    self._sessions.pop(cid, None)
                    to_close.append(sess)
        for sess in to_close:
            try:
                sess.close(graceful=True)
            except Exception:
                pass
        return len(to_close)

    def _spawn_process(
        self,
        *,
        conversation_id: str,
        run_id: str,
        fingerprint: tuple[Any, ...],
        exe: str,
        cwd: str,
        model: str,
        permission_mode: str,
        resume_session_id: str,
        mcp_endpoint: str,
        mcp_groups: list[str],
        reservation: _WarmSlotReservation | None = None,
    ) -> CodexAppServerSession:
        if reservation is not None and (reservation.abort_event.is_set() or reservation.closed):
            raise _WarmAbortedError("codex app-server aborted before Popen")
        warm_token = ""
        mcp_cmd: list[str] | None = None
        mcp_env: dict[str, str] | None = None
        if mcp_endpoint and mcp_groups:
            warm_token = CE.issue_run_mcp_token(
                conversation_id,
                run_id=run_id,
                groups=mcp_groups,
                permission_mode=permission_mode,
                persistent=True,
            )
            mcp_cmd = mcp_server_command()
            mcp_env = {
                "PYTHONPATH": CE._modot_pythonpath(),
                "MODOT_MCP_URL": mcp_endpoint,
                "MODOT_MCP_TOKEN": warm_token,
                "MODOT_CONVERSATION_ID": conversation_id,
                "MODOT_RUN_ID": run_id,
                "MODOT_MCP_GROUPS": ",".join(mcp_groups),
            }

        argv = build_codex_app_server_command(exe, mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env)
        env = CE.ensure_subprocess_env(exe, extra_env={"MODOT_CONVERSATION_ID": conversation_id})
        win_job: _WinProcessJob | None = None
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                start_new_session=(not CE.IS_WINDOWS),
                creationflags=CE._CREATE_NO_WINDOW,
            )
            win_job = _attach_win_job(proc)
            if reservation is not None and not reservation.attach_proc(proc, win_job=win_job):
                win_job = None
                raise _WarmAbortedError("codex app-server aborted after Popen")
        except Exception:
            if win_job is not None:
                win_job.terminate_and_close()
            if warm_token:
                CE.revoke_mcp_session_token(warm_token)
            raise

        sess = CodexAppServerSession(
            conversation_id=conversation_id,
            fingerprint=fingerprint,
            cwd=cwd,
            model=model,
            permission_mode=permission_mode,
            proc=proc,
            warm_mcp_token=warm_token,
            thread_id=resume_session_id,
            abort_event=(reservation.abort_event if reservation is not None else None),
            win_job=win_job,
        )
        sess.busy = True
        if reservation is not None and not reservation.attach_session(sess):
            raise _WarmAbortedError("codex app-server aborted")
        return sess

    def _handshake_session(
        self,
        sess: CodexAppServerSession,
        *,
        cwd: str,
        model: str,
        permission_mode: str,
        resume_session_id: str,
    ) -> None:
        init_id = sess.send_rpc(
            "initialize",
            {"clientInfo": {"name": "modot-cli-hub", "title": "Modot CLI Hub", "version": "1.1.6"}},
        )
        init_res = sess.wait_response(init_id, timeout=_RPC_INIT_TIMEOUT_SEC)
        if init_res.get("error"):
            raise RuntimeError(f"initialize failed: {init_res['error']}")
        sess.send_rpc("initialized", {}, is_notification=True)

        sb = _SANDBOX_MAP.get(permission_mode, "workspace-write")
        approval_policy = "untrusted" if permission_mode == "ask" else "never"
        base_params: dict[str, Any] = {
            "cwd": cwd,
            "approvalPolicy": approval_policy,
            "sandbox": sb,
        }
        if model and model.lower() != "default":
            base_params["model"] = model

        if resume_session_id:
            r_params = dict(base_params)
            r_params["threadId"] = resume_session_id
            rid = sess.send_rpc("thread/resume", r_params)
            r_res = sess.wait_response(rid, timeout=_RPC_THREAD_TIMEOUT_SEC)
            if r_res.get("error"):
                raise RuntimeError(f"thread/resume failed: {r_res['error']}")
            tid = str(((r_res.get("result") or {}).get("thread") or {}).get("id") or resume_session_id)
        else:
            sid_req = sess.send_rpc("thread/start", base_params)
            s_res = sess.wait_response(sid_req, timeout=_RPC_THREAD_TIMEOUT_SEC)
            if s_res.get("error"):
                raise RuntimeError(f"thread/start failed: {s_res['error']}")
            tid = str(((s_res.get("result") or {}).get("thread") or {}).get("id") or "")
        if not tid:
            raise RuntimeError("codex app-server returned empty thread id")
        sess.external_session_id = tid

    def _spawn_and_bind(
        self,
        *,
        conversation_id: str,
        run_id: str,
        fingerprint: tuple[Any, ...],
        exe: str,
        cwd: str,
        model: str,
        permission_mode: str,
        resume_session_id: str,
        mcp_endpoint: str,
        mcp_groups: list[str],
        reservation: _WarmSlotReservation | None = None,
    ) -> CodexAppServerSession:
        sess = self._spawn_process(
            conversation_id=conversation_id,
            run_id=run_id,
            fingerprint=fingerprint,
            exe=exe,
            cwd=cwd,
            model=model,
            permission_mode=permission_mode,
            resume_session_id=resume_session_id,
            mcp_endpoint=mcp_endpoint,
            mcp_groups=mcp_groups,
            reservation=reservation,
        )
        try:
            self._handshake_session(
                sess,
                cwd=cwd,
                model=model,
                permission_mode=permission_mode,
                resume_session_id=resume_session_id,
            )
            return sess
        except Exception:
            sess.close(graceful=False)
            raise

    def run_turn_stream(
        self,
        *,
        conversation_id: str,
        run_id: str,
        prompt: str,
        cwd: str,
        exe: str,
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        resume_session_id: str = "",
        mcp_endpoint: str = "",
        mcp_groups: list[str] | None = None,
        extra_read_dirs: list[str] | None = None,
    ) -> Iterator[str]:
        cid = str(conversation_id or "").strip()
        if not cid:
            yield json.dumps({"_modot_warm": True, "fallback": "missing_conversation_id"}, ensure_ascii=False)
            return

        cwd_str = CE._canonical_cwd(cwd)
        eff_model = str(model or "").strip()
        if eff_model.lower() == "default":
            eff_model = ""
        eff_effort = str(effort or "").strip().lower()
        pm = str(permission_mode or "workspace").strip().lower()
        groups = sorted({str(g).strip() for g in (mcp_groups or ()) if str(g).strip()})
        # 指纹绑定 mcp 与 cwd/permission；model/effort 支持在同一 app-server 线程内逐轮覆写
        fingerprint = (exe, cwd_str, pm, tuple(groups))

        conv_lock = self._conv_lock(cid)
        conv_lock.acquire()
        sess: CodexAppServerSession | None = None
        reservation: _WarmSlotReservation | None = None
        completed_cleanly = False
        try:
            to_close: list[CodexAppServerSession | _WarmSlotReservation] = []
            fallback_reason = ""
            with self._lock:
                existing = self._sessions.get(cid)
                if existing is not None:
                    sid_ok = (
                        isinstance(existing, CodexAppServerSession)
                        and (
                            (bool(resume_session_id) and existing.external_session_id == resume_session_id)
                            or ((not resume_session_id) and existing.turns_served == 0)
                        )
                    )
                    if isinstance(existing, CodexAppServerSession) and existing.is_alive() and existing.fingerprint == fingerprint and sid_ok:
                        existing.busy = True
                        existing.abort_event.clear()
                        existing.last_active_at = time.monotonic()
                        existing.drain_stale_messages()
                        if existing.warm_mcp_token:
                            CE.update_mcp_token_run_id(
                                existing.warm_mcp_token,
                                run_id=run_id,
                                permission_mode=pm,
                                groups=groups,
                            )
                        sess = existing
                    else:
                        self._sessions.pop(cid, None)
                        to_close.append(existing)

                if sess is None:
                    limit = self.max_sessions
                    while len(self._sessions) >= limit:
                        idle_cands = [s for s in self._sessions.values() if not s.busy]
                        if not idle_cands:
                            fallback_reason = "pool_full"
                            break
                        victim = min(idle_cands, key=lambda s: s.last_active_at)
                        self._sessions.pop(victim.conversation_id, None)
                        to_close.append(victim)

                    if not fallback_reason:
                        # 持锁原子占位，防止并发冷启绕过 max_sessions 且消除慢握手期间 abort 盲区
                        reservation = _WarmSlotReservation(
                            engine_id="codex",
                            conversation_id=cid,
                            cwd=cwd_str,
                            norm_cwd=CE._norm_dir(cwd_str) if cwd_str else "",
                            model=eff_model,
                            external_session_id=resume_session_id,
                        )
                        self._sessions[cid] = reservation
                        self._ensure_reaper()

            # 严禁在持 self._lock 期间调用 old.close() 或 yield（防止 HTTP 阻塞导致全局死锁）
            for old in to_close:
                try:
                    old.close(graceful=True)
                except Exception:
                    pass

            if fallback_reason:
                yield json.dumps({"_modot_warm": True, "fallback": fallback_reason}, ensure_ascii=False)
                return

            warm_hit = sess is not None
            if sess is None:
                try:
                    sess = self._spawn_process(
                        conversation_id=cid,
                        run_id=run_id,
                        fingerprint=fingerprint,
                        exe=exe,
                        cwd=cwd_str,
                        model=eff_model,
                        permission_mode=pm,
                        resume_session_id=resume_session_id,
                        mcp_endpoint=mcp_endpoint,
                        mcp_groups=groups,
                        reservation=reservation,
                    )
                except _WarmAbortedError:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                except Exception as exc:
                    yield json.dumps(
                        {"_modot_warm": True, "fallback": f"codex_app_server_init:{str(exc)[:180]}"},
                        ensure_ascii=False,
                    )
                    return

                with self._lock:
                    if reservation is not None and (self._sessions.get(cid) is not reservation or reservation.abort_event.is_set()):
                        aborted_spawn = True
                    else:
                        self._sessions[cid] = sess
                        self._ensure_reaper()
                        aborted_spawn = False
                if aborted_spawn:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return

                # 慢握手（initialize + thread/start|resume，最长可达 27s）前先发出 starting 帧，
                # 让客户端立刻掌握 PID 并持续轮询 should_stop()，同时不阻塞在首行读取超时上。
                yield json.dumps(
                    {
                        "_modot_warm": True,
                        "_modot_warm_starting": True,
                        "engineId": "codex",
                        "protocol": "app-server",
                        "warmHit": False,
                        "pid": sess.proc.pid,
                        "turnsServed": 0,
                    },
                    ensure_ascii=False,
                )

                try:
                    self._handshake_session(
                        sess,
                        cwd=cwd_str,
                        model=eff_model,
                        permission_mode=pm,
                        resume_session_id=resume_session_id,
                    )
                except _WarmAbortedError:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                except Exception as exc:
                    yield json.dumps(
                        {"_modot_warm": True, "fallback": f"codex_app_server_init:{str(exc)[:180]}"},
                        ensure_ascii=False,
                    )
                    return

            sess.current_run_id = str(run_id or "")
            turn_params: dict[str, Any] = {
                "threadId": sess.external_session_id,
                "input": [{"type": "text", "text": prompt}],
                "cwd": cwd_str,
                "approvalPolicy": "untrusted" if pm == "ask" else "never",
            }
            if eff_model:
                turn_params["model"] = eff_model
                sess.model = eff_model
            if eff_effort in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}:
                turn_params["effort"] = eff_effort

            try:
                turn_req_id = sess.send_rpc("turn/start", turn_params)
            except _WarmNotWritten:
                if not warm_hit:
                    yield json.dumps({"_modot_warm": True, "fallback": "codex_app_server_pipe"}, ensure_ascii=False)
                    return
                broken = sess
                respawn_resv = _WarmSlotReservation(
                    engine_id="codex",
                    conversation_id=cid,
                    cwd=cwd_str,
                    norm_cwd=CE._norm_dir(cwd_str) if cwd_str else "",
                    model=eff_model,
                    external_session_id=resume_session_id or broken.external_session_id,
                )
                with self._lock:
                    if broken.abort_event.is_set():
                        self._sessions.pop(cid, None)
                        respawn_aborted = True
                    else:
                        self._sessions[cid] = respawn_resv
                        respawn_aborted = False
                broken.close(graceful=False)
                sess = None
                reservation = respawn_resv
                if respawn_aborted:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                warm_hit = False
                try:
                    sess = self._spawn_process(
                        conversation_id=cid,
                        run_id=run_id,
                        fingerprint=fingerprint,
                        exe=exe,
                        cwd=cwd_str,
                        model=eff_model,
                        permission_mode=pm,
                        resume_session_id=resume_session_id or broken.external_session_id,
                        mcp_endpoint=mcp_endpoint,
                        mcp_groups=groups,
                        reservation=respawn_resv,
                    )
                    with self._lock:
                        if self._sessions.get(cid) is not respawn_resv or respawn_resv.abort_event.is_set():
                            raise _WarmAbortedError("codex app-server respawn aborted")
                        self._sessions[cid] = sess
                        self._ensure_reaper()
                    yield json.dumps(
                        {
                            "_modot_warm": True,
                            "_modot_warm_starting": True,
                            "engineId": "codex",
                            "protocol": "app-server",
                            "warmHit": False,
                            "pid": sess.proc.pid,
                            "turnsServed": 0,
                        },
                        ensure_ascii=False,
                    )
                    self._handshake_session(
                        sess,
                        cwd=cwd_str,
                        model=eff_model,
                        permission_mode=pm,
                        resume_session_id=resume_session_id or broken.external_session_id,
                    )
                    sess.current_run_id = str(run_id or "")
                    turn_params["threadId"] = sess.external_session_id
                except _WarmAbortedError:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                except Exception as exc:
                    yield json.dumps(
                        {"_modot_warm": True, "fallback": f"codex_app_server_respawn:{str(exc)[:180]}"},
                        ensure_ascii=False,
                    )
                    return
                # 已过握手，写入异常不得复用初始化失败的回退分支。
                turn_req_id = sess.send_rpc("turn/start", turn_params)

            yield json.dumps(
                {
                    "_modot_warm": True,
                    "engineId": "codex",
                    "protocol": "app-server",
                    "warmHit": warm_hit,
                    "pid": sess.proc.pid,
                    "turnsServed": sess.turns_served,
                },
                ensure_ascii=False,
            )
            yield json.dumps({"type": "thread.started", "thread_id": sess.external_session_id}, ensure_ascii=False)

            last_usage: dict[str, Any] = {}
            streamed_reasoning: set[str] = set()
            last_emit_at = time.monotonic()
            abort_deadline: float | None = None

            while True:
                if sess.abort_event.is_set():
                    if abort_deadline is None:
                        if sess.try_interrupt_turn():
                            abort_deadline = time.monotonic() + _INTERRUPT_GRACE_SEC
                        else:
                            yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                            return
                    elif time.monotonic() >= abort_deadline:
                        yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                        return

                try:
                    msg = sess.msg_queue.get(timeout=0.2)
                except queue.Empty:
                    if sess.proc.poll() is not None and sess.msg_queue.empty():
                        yield json.dumps(
                            {
                                "_modot_warm_end": True,
                                "eof": True,
                                "exitCode": sess.proc.returncode,
                                "stderr": sess.stderr_tail[-8:],
                            },
                            ensure_ascii=False,
                        )
                        return
                    now_hb = time.monotonic()
                    if (now_hb - last_emit_at) >= _HEARTBEAT_INTERVAL_SEC:
                        last_emit_at = now_hb
                        yield '{"_modot_warm_ping":true}'
                    continue

                if msg is None:
                    yield json.dumps(
                        {
                            "_modot_warm_end": True,
                            "eof": True,
                            "exitCode": sess.proc.returncode,
                            "stderr": sess.stderr_tail[-8:],
                        },
                        ensure_ascii=False,
                    )
                    return

                # 服务端反向请求（审批/交互）：ask 档非阻塞等待用户审批并持续发保活心跳，防卡死与误超时
                if "method" in msg and "id" in msg:
                    req_m = str(msg.get("method") or "")
                    is_appr_req = sess.permission_mode == "ask" and req_m in {
                        "item/commandExecution/requestApproval",
                        "item/fileChange/requestApproval",
                        "item/permissions/requestApproval",
                        "execCommandApproval",
                        "applyPatchApproval",
                    }
                    if is_appr_req:
                        appr_key = str(msg.get("id"))
                        yield json.dumps({"_modot_warm_approval_wait": True, "id": appr_key}, ensure_ascii=False)
                        t_appr = threading.Thread(target=sess.handle_server_request, args=(msg,), daemon=True)
                        t_appr.start()
                        while t_appr.is_alive():
                            t_appr.join(timeout=0.2)
                            now_hb = time.monotonic()
                            if (now_hb - last_emit_at) >= _HEARTBEAT_INTERVAL_SEC:
                                last_emit_at = now_hb
                                yield '{"_modot_warm_ping":true}'
                        yield json.dumps({"_modot_warm_approval_wait": False, "id": appr_key}, ensure_ascii=False)
                        last_emit_at = time.monotonic()
                    else:
                        sess.handle_server_request(msg)
                    continue

                # `turn/start` RPC 响应
                if msg.get("id") == turn_req_id and "method" not in msg:
                    if msg.get("error"):
                        emsg = str((msg["error"] or {}).get("message") or msg["error"])
                        yield json.dumps({"type": "turn.failed", "error": {"message": emsg}}, ensure_ascii=False)
                        yield json.dumps(
                            {"_modot_warm_end": True, "ok": False, "error": emsg},
                            ensure_ascii=False,
                        )
                        return
                    turn_id = str(((msg.get("result") or {}).get("turn") or {}).get("id") or "")
                    if turn_id:
                        sess.active_turn_id = turn_id
                    continue

                if "method" not in msg:
                    continue

                # 仅处理当前线程通知
                p_tid = str((msg.get("params") or {}).get("threadId") or "")
                if p_tid and sess.external_session_id and p_tid != sess.external_session_id:
                    continue

                if msg.get("method") == "turn/started":
                    t_id = str(((msg.get("params") or {}).get("turn") or {}).get("id") or "")
                    if t_id:
                        sess.active_turn_id = t_id

                out_lines, is_term, is_err = translate_app_server_notification(
                    msg,
                    last_usage=last_usage,
                    streamed_reasoning=streamed_reasoning,
                )
                for ol in out_lines:
                    last_emit_at = time.monotonic()
                    yield ol

                if is_term:
                    sess.active_turn_id = ""
                    sess.turns_served += 1
                    sess.last_active_at = time.monotonic()
                    was_aborted = sess.abort_event.is_set()
                    # 原生 turn/interrupt 正常收尾时保留常驻进程，下一轮依旧暖命中！
                    completed_cleanly = True
                    yield json.dumps(
                        {
                            "_modot_warm_end": True,
                            "ok": (not is_err) and (not was_aborted),
                            "aborted": was_aborted,
                            "externalSessionId": sess.external_session_id,
                        },
                        ensure_ascii=False,
                    )
                    return
        finally:
            if sess is not None:
                sess.active_turn_id = ""
                if completed_cleanly and sess.is_alive():
                    with self._lock:
                        sess.busy = False
                        sess.abort_event.clear()
                        sess.last_active_at = time.monotonic()
                else:
                    with self._lock:
                        if self._sessions.get(cid) in (sess, reservation):
                            self._sessions.pop(cid, None)
                    try:
                        sess.close(graceful=False)
                    except Exception:
                        pass
            elif reservation is not None:
                with self._lock:
                    if self._sessions.get(cid) is reservation:
                        self._sessions.pop(cid, None)
                try:
                    reservation.close(graceful=False)
                except Exception:
                    pass
            conv_lock.release()

    def abort_session(self, conversation_id: str) -> bool:
        """优先向运行中的 Codex 发送原生 `turn/interrupt`；若空闲或无法优雅打断则立即释放。"""
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            sess = self._sessions.get(cid)
            if sess is None:
                return False
            if (
                isinstance(sess, CodexAppServerSession)
                and sess.busy
                and sess.external_session_id
                and sess.active_turn_id
                and sess.is_alive()
            ):
                sess.abort_event.set()
                sess.try_interrupt_turn()
                return True
            self._sessions.pop(cid, None)
        sess.close(graceful=False)
        return True

    def close_session(self, conversation_id: str, *, graceful: bool = True) -> bool:
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            sess = self._sessions.pop(cid, None)
        if sess is None:
            return False
        sess.close(graceful=(graceful and not sess.busy))
        return True

    def release_all(self, *, idle_only: bool = False) -> int:
        released, _ = self.release_with_stats(idle_only=idle_only)
        return released

    def release_with_stats(self, *, idle_only: bool = True) -> tuple[int, int]:
        to_close: list[CodexAppServerSession] = []
        skipped_busy = 0
        with self._lock:
            for cid, sess in list(self._sessions.items()):
                if idle_only and sess.busy:
                    skipped_busy += 1
                    continue
                self._sessions.pop(cid, None)
                to_close.append(sess)
        for sess in to_close:
            try:
                sess.close(graceful=(not sess.busy))
            except Exception:
                pass
        return len(to_close), skipped_busy

    def safe_release_session(self, conversation_id: str, *, force: bool = False) -> tuple[bool, bool]:
        cid = str(conversation_id or "").strip()
        if not cid:
            return False, False
        with self._lock:
            sess = self._sessions.get(cid)
            if sess is None:
                return False, False
            if sess.busy and not force:
                return False, True
            self._sessions.pop(cid, None)
        sess.close(graceful=(not sess.busy))
        return True, False

    def shutdown_all(self) -> None:
        self._reaper_stop.set()
        self.release_all(idle_only=False)

    def status_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            items = list(self._sessions.values())
        rows: list[dict[str, Any]] = []
        total_ram = 0.0
        for s in items:
            alive = s.is_alive()
            pid_v = s.proc.pid if getattr(s, "proc", None) is not None else 0
            ram = process_ram_mb(pid_v) if (alive and pid_v) else 0.0
            total_ram += ram
            rows.append(
                {
                    "engineId": "codex",
                    "protocol": "app-server",
                    "conversationId": s.conversation_id,
                    "pid": pid_v,
                    "alive": alive,
                    "busy": s.busy,
                    "turnsServed": s.turns_served,
                    "idleSec": round(max(0.0, now - s.last_active_at), 1),
                    "ramMb": ram,
                    "model": s.model,
                    "externalSessionId": s.external_session_id,
                    "cwd": s.cwd,
                }
            )
        busy_cnt = sum(1 for r in rows if r["busy"])
        return {
            "engineId": "codex",
            "protocol": "app-server",
            "count": len(rows),
            "busyCount": busy_cnt,
            "idleCount": len(rows) - busy_cnt,
            "maxSessions": self.max_sessions,
            "ttlSec": self.ttl_sec,
            "totalRamMb": round(total_ram, 1),
            "sessions": rows,
        }


POOL = CodexAppServerPool()
register_pool("codex", POOL)
