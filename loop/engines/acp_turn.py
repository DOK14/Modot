#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 CLI 标准 ACP（Agent Client Protocol）双向审批轮次执行器（方案 B）。

面向在「请求批准（`ask`）」档位下需要真实弹窗审批的官方 ACP CLI：
- Google Antigravity (`agy acp`)
- Tencent WorkBuddy (`codebuddy --acp --permission-mode default`)

核心特性：
1. 握手 `initialize` -> `session/load`（续聊失败自动回退 `session/new`）-> 可选 `session/set_model` -> `session/prompt`；
2. 收到服务端反向 RPC `session/request_permission` 时：
   - 若目标是 Modot Local MCP 工具（Modot 后端已有独立审批），直接放行避免双弹窗；
   - 其余原生命令执行/文件修改请求，统一通过 `approval_bridge.request_cli_tool_approval()` 弹出 Modot 原生审批卡
     （支持「批准这一次 / 本会话允许 / 拒绝」以及等待期间升档自动放行）；
3. 实时将 ACP `session/update` 通知映射为 Modot 6 原语 IR（思考流 / 正文流 / 工具步骤 / 用量）并支持毫秒级 Stop 取消。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from .agy import _prepare_agy_workspace_mcp, overlay_wait_controls, OverlayWaitStopped
from .approval_bridge import is_modot_mcp_tool_name, request_cli_tool_approval
from .common import (
    IS_WINDOWS,
    _CREATE_NO_WINDOW,
    _classify_tool_kind,
    _human_tool_title,
    _is_async_background_tool,
    _is_wait_capable_tool,
    _normalize_tool_name,
    _wrap_windows_argv,
    ensure_subprocess_env,
    ir_attention,
    ir_message,
    ir_session,
    ir_step,
    ir_thought,
    ir_usage,
)
from .workspace_diff import _kill_process_tree

_ACP_INIT_TIMEOUT_SEC = 18.0
_ACP_SESSION_TIMEOUT_SEC = 20.0
_ACP_SET_MODEL_TIMEOUT_SEC = 6.0


def _build_acp_argv(
    engine_id: str,
    exe_path: str,
    *,
    cwd: str,
    mcp_bridge_cmd: list[str] | None,
    mcp_bridge_env: dict[str, str] | None,
    temp_files: list[Path],
    cleanup_hooks: list[Callable[[], None]],
    extra_read_dirs: list[str] | None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """构造 AGY / WorkBuddy 的 ACP stdio 启动参数与可选 `session/new` mcpServers 列表。"""
    eid = str(engine_id or "").strip().lower()
    mcp_servers_param: list[dict[str, Any]] = []

    if eid == "agy":
        argv = [
            exe_path, "acp",
            "--app-data-dir", "antigravity",
            "--sandbox",
            "--disable-telemetry",
            "--log-file", os.devnull,
        ]
        if mcp_bridge_cmd and cwd:
            hook = _prepare_agy_workspace_mcp(cwd, mcp_bridge_cmd, mcp_bridge_env)
            if hook is not None:
                cleanup_hooks.append(hook)
        if cwd:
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
                            argv.extend(["--add-dir", str(common_git)])
            except OSError:
                pass
        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass
        return _wrap_windows_argv(argv), mcp_servers_param

    if eid == "workbuddy":
        argv = [exe_path, "--acp", "--permission-mode", "default"]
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
            tf = Path(tempfile.gettempdir()) / f"modot-wb-acp-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            temp_files.append(tf)
            argv.extend(["--mcp-config", str(tf), "--strict-mcp-config", "--allowedTools", "mcp__modot__*"])
        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass
        return _wrap_windows_argv(argv), mcp_servers_param

    raise ValueError(f"Unsupported ACP engine: {engine_id}")


def _resolve_acp_model_selection(requested_model: str, session_result: dict[str, Any]) -> dict[str, Any]:
    """解析 ACP 模型选择状态：区分请求模型、当前已确认模型以及是否需要发 `session/set_model`。"""
    want = str(requested_model or "").strip()
    models_obj = session_result.get("models") if isinstance(session_result.get("models"), dict) else {}
    cur_mid = str(models_obj.get("currentModelId") or "").strip()
    avail = models_obj.get("availableModels") if isinstance(models_obj.get("availableModels"), list) else []

    if not want or want.lower() in {"default", "default-model"}:
        return {
            "requestedModel": want,
            "currentModel": cur_mid,
            "resolvedModel": cur_mid,
            "targetModelId": "",
            "needsSwitch": False,
            "matchedDisplayName": False,
        }

    want_low = want.lower()
    resolved_mid = want
    matched_display_name = False
    for row in avail:
        if not isinstance(row, dict):
            continue
        mid = str(row.get("modelId") or row.get("id") or "").strip()
        name = str(row.get("name") or "").strip()
        if mid and mid.lower() == want_low:
            resolved_mid = mid
            break
        if mid and name and name.lower() == want_low:
            resolved_mid = mid
            matched_display_name = True
            break

    already_selected = bool(cur_mid and cur_mid.lower() == resolved_mid.lower())
    return {
        "requestedModel": want,
        "currentModel": cur_mid,
        "resolvedModel": resolved_mid,
        "targetModelId": "" if already_selected else resolved_mid,
        "needsSwitch": not already_selected,
        "matchedDisplayName": matched_display_name,
    }


def _resolve_acp_model_id(requested_model: str, session_result: dict[str, Any]) -> str:
    """将用户/配置模型名（ID 或显示名）精准匹配到 ACP `availableModels` 中的 `modelId`。"""
    return str(_resolve_acp_model_selection(requested_model, session_result).get("targetModelId") or "")


def _validate_acp_set_model_result(res_obj: Any, target_mid: str, fallback_current: str = "") -> tuple[bool, str, str]:
    """校验 `session/set_model` 的 JSON-RPC result 字段，返回 `(ok, confirmed_model, error_detail)`。"""
    if res_obj is True:
        return True, target_mid, ""
    if isinstance(res_obj, dict):
        flags = [res_obj[k] for k in ("ok", "accepted", "success") if k in res_obj]
        if any(flag is not True for flag in flags) or res_obj.get("error"):
            models_sub = res_obj.get("models") if isinstance(res_obj.get("models"), dict) else {}
            cur = str(res_obj.get("currentModelId") or models_sub.get("currentModelId") or fallback_current).strip()
            detail = str(res_obj.get("error") or res_obj.get("message") or "服务端拒绝切换模型").strip()
            return False, cur, detail
        models_sub = res_obj.get("models") if isinstance(res_obj.get("models"), dict) else {}
        echoed = str(res_obj.get("currentModelId") or res_obj.get("modelId") or models_sub.get("currentModelId") or "").strip()
        if echoed:
            if echoed.lower() != target_mid.lower():
                return False, echoed, f"服务端实际模型仍为「{echoed}」，与请求的「{target_mid}」不一致"
            return True, echoed, ""
        # 标准 ACP 成功回执为空对象，可携带 _meta 扩展。
        if flags or not (res_obj.keys() - {"_meta"}):
            return True, target_mid, ""
    detail = "服务端拒绝切换模型" if res_obj is False else "无法确认选模回执"
    return False, fallback_current, detail


def _pick_acp_permission_outcome(
    options: list[Any],
    decision: str,
    granted_for_session: bool,
) -> dict[str, Any]:
    """将 Modot 审批结果 `(decision, granted_for_session)` 映射为标准 ACP `RequestPermissionOutcome`。"""
    if decision == "cancel":
        return {"outcome": "cancelled"}
    valid_opts = [o for o in (options or ()) if isinstance(o, dict) and o.get("optionId")]
    if decision == "allow":
        if granted_for_session:
            for o in valid_opts:
                if str(o.get("kind") or "").lower() == "allow_always":
                    return {"outcome": "selected", "optionId": str(o["optionId"])}
        for o in valid_opts:
            if str(o.get("kind") or "").lower() == "allow_once":
                return {"outcome": "selected", "optionId": str(o["optionId"])}
        for o in valid_opts:
            if str(o.get("kind") or "").lower().startswith("allow"):
                return {"outcome": "selected", "optionId": str(o["optionId"])}
        if valid_opts:
            return {"outcome": "selected", "optionId": str(valid_opts[0]["optionId"])}
        return {"outcome": "selected", "optionId": "allow"}
    # deny
    for o in valid_opts:
        if str(o.get("kind") or "").lower() == "reject_once":
            return {"outcome": "selected", "optionId": str(o["optionId"])}
    for o in valid_opts:
        if str(o.get("kind") or "").lower().startswith("reject"):
            return {"outcome": "selected", "optionId": str(o["optionId"])}
    return {"outcome": "cancelled"}


def _extract_acp_tool_request_fields(params: dict[str, Any], engine_id: str, cwd: str) -> dict[str, Any]:
    """从 ACP `session/request_permission` 参数中提取统一的工具名、类型、命令与目标路径。"""
    tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    meta = tc.get("_meta") if isinstance(tc.get("_meta"), dict) else {}
    raw_in = tc.get("rawInput") if isinstance(tc.get("rawInput"), dict) else (
        tc.get("args") if isinstance(tc.get("args"), dict) else {}
    )
    tool_name = str(
        tc.get("name")
        or meta.get("codebuddy.ai/toolName")
        or meta.get("toolName")
        or tc.get("kind")
        or "tool"
    ).strip()
    tool_kind = str(tc.get("kind") or "").strip()
    title = str(tc.get("title") or "").strip()
    command = str(
        raw_in.get("CommandLine")
        or raw_in.get("command")
        or raw_in.get("cmd")
        or ""
    ).strip()
    path = str(
        raw_in.get("TargetFile")
        or raw_in.get("AbsolutePath")
        or raw_in.get("file_path")
        or raw_in.get("filePath")
        or raw_in.get("path")
        or ""
    ).strip()
    reason = str(raw_in.get("description") or raw_in.get("toolSummary") or params.get("reason") or "").strip()
    return {
        "tool_name": tool_name,
        "tool_kind": tool_kind,
        "title": title,
        "command": command,
        "path": path,
        "cwd": str(raw_in.get("Cwd") or raw_in.get("cwd") or cwd or "").strip(),
        "reason": reason,
        "args": raw_in,
    }


def _emit_ir_to_state(state: Any, ev: dict[str, Any]) -> None:
    """将 ACP 翻译出的 Modot 6 原语 IR 同步写入 `_CliTurnState` 并触发前端回调。"""
    etype = ev.get("type")
    if etype == "session" and ev.get("sessionId"):
        state.external_session_id = str(ev["sessionId"])
    elif etype == "message":
        if hasattr(state, "record_message_event"):
            if state.record_message_event(ev):
                return
        elif ev.get("delta"):
            state.message_chunks.append(ev.get("text") or "")
        else:
            state.final_message = str(ev.get("text") or "")
    elif etype == "usage":
        ev_prompt = int(ev.get("promptTokens") or ev.get("inputTokens") or 0)
        ev_in = int(ev.get("inputTokens") or 0)
        ev_cached = int(ev.get("cachedTokens") or 0)
        ev_out = int(ev.get("outputTokens") or 0)
        ev_reason = int(ev.get("reasoningTokens") or 0)
        if ev_prompt > 0:
            state.usage_total["promptTokens"] = ev_prompt
            state.usage_total["inputTokens"] = ev_in
            state.usage_total["cachedTokens"] = ev_cached
            state.has_step_prompt = True
        state.usage_total["outputTokens"] += ev_out
        state.usage_total["reasoningTokens"] += ev_reason
    elif etype == "step":
        st_state = str(ev.get("state") or "running").strip().lower()
        tname_ev = str(ev.get("tool") or "").strip()
        sid_ev = str(ev.get("stepId") or "").strip()
        ev_args = ev.get("args") if isinstance(ev.get("args"), dict) else None
        ev_detail = str(ev.get("detail") or "")
        if st_state in {"completed", "failed"}:
            state.step_count += 1
        with state.lock:
            if st_state == "running" and _is_wait_capable_tool(tname_ev):
                wkey = sid_ev or _normalize_tool_name(tname_ev) or f"acp_wait_{state.step_count + 1}"
                if wkey not in state.active_wait_steps:
                    state.active_wait_steps.add(wkey)
                    state.wait_step_count += 1
            elif st_state in {"completed", "failed"}:
                norm_tn = _normalize_tool_name(tname_ev)
                if sid_ev and sid_ev in state.active_wait_steps:
                    state.active_wait_steps.discard(sid_ev)
                elif norm_tn and norm_tn in state.active_wait_steps:
                    state.active_wait_steps.discard(norm_tn)
                elif _is_wait_capable_tool(tname_ev) and not sid_ev:
                    state.active_wait_steps = {
                        k for k in state.active_wait_steps if str(k).startswith("acp_appr:")
                    }
            if _is_async_background_tool(tname_ev, ev_args, ev_detail):
                if not state.has_async_background:
                    state.has_async_background = True
                    if state.wait_step_count == 0:
                        state.wait_step_count += 1
    elif etype == "attention":
        err_t = str(ev.get("text") or "").strip()
        if err_t and ev.get("level", "error") == "error" and err_t not in state.seen_errors:
            state.seen_errors.add(err_t)
            state.errors.append(err_t)

    if state.on_ir is not None:
        try:
            state.on_ir(ev)
        except Exception:
            pass


def _translate_acp_update_to_ir(engine_id: str, msg: dict[str, Any], seen_tool_args: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """将 ACP `session/update` 通知映射为标准 Modot `ir_*` 事件。"""
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    upd = params.get("update") if isinstance(params.get("update"), dict) else params
    utype = str(upd.get("sessionUpdate") or upd.get("type") or "").strip().lower()
    prefix = "AGY · " if engine_id == "agy" else ("WorkBuddy · " if engine_id == "workbuddy" else f"{engine_id} · ")

    if utype in {"agent_thought_chunk", "thought", "reasoning"}:
        content = upd.get("content")
        txt = content.get("text") if isinstance(content, dict) else (upd.get("text") or "")
        if txt:
            return [ir_thought(str(txt), delta=(utype == "agent_thought_chunk"))]
        return []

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
            prev = seen_tool_args.setdefault(tid, {})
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
            # WorkBuddy 流式拼参期间会发无 status 的增量 tool_call_update，避免刷屏重复 step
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


def run_acp_approval_turn(
    *,
    engine_id: str,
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
    """在「请求批准（`ask`）」档位下通过官方 ACP 协议执行单轮任务并桥接 Modot 审批卡。

    若初始化/建会话阶段失败且尚未输出内容，返回 `None` 以便调用方安全回退；
    其余情况返回与 `_try_run_agy_warm_turn` 兼容的 `{rc, stopped, timedOut, timeoutKind, stderrLines}` 字典。
    """
    temp_files: list[Path] = []
    cleanup_hooks: list[Callable[[], None]] = []
    proc: subprocess.Popen | None = None
    stderr_lines: list[str] = []
    t_out: threading.Thread | None = None
    t_err: threading.Thread | None = None

    def _close_pipe(pipe) -> None:
        try:
            pipe.close()
        except OSError:
            pass

    try:
        with overlay_wait_controls(should_stop, started_at + wall_limit):
            argv, mcp_servers_param = _build_acp_argv(
                engine_id,
                exe,
                cwd=cwd,
                mcp_bridge_cmd=mcp_bridge_cmd,
                mcp_bridge_env=mcp_bridge_env,
                temp_files=temp_files,
                cleanup_hooks=cleanup_hooks,
                extra_read_dirs=extra_read_dirs,
            )
        env = ensure_subprocess_env(exe, extra_env={"MODOT_CONVERSATION_ID": conversation_id})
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
            start_new_session=(not IS_WINDOWS),
            creationflags=_CREATE_NO_WINDOW,
        )

        msg_q: queue.Queue[dict[str, Any] | None] = queue.Queue()
        write_lock = threading.Lock()
        next_id = [0]

        def _send(payload: dict[str, Any]) -> None:
            if proc is None or proc.stdin is None:
                return
            with write_lock:
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()

        def _send_rpc(method: str, params: dict[str, Any]) -> int:
            next_id[0] += 1
            rid = next_id[0]
            _send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
            return rid

        def _read_out() -> None:
            assert proc is not None and proc.stdout is not None
            try:
                for raw in proc.stdout:
                    s = raw.strip()
                    if not s or not s.startswith("{"):
                        continue
                    try:
                        obj = json.loads(s)
                    except ValueError:
                        continue
                    if isinstance(obj, dict):
                        msg_q.put(obj)
            except Exception:
                pass
            finally:
                msg_q.put(None)
                _close_pipe(proc.stdout)

        def _read_err() -> None:
            assert proc is not None and proc.stderr is not None
            try:
                for raw in proc.stderr:
                    s = raw.strip()
                    if s:
                        stderr_lines.append(s[:500])
                        if len(stderr_lines) > 40:
                            del stderr_lines[:-40]
            except Exception:
                pass
            finally:
                _close_pipe(proc.stderr)

        t_out = threading.Thread(target=_read_out, daemon=True)
        t_err = threading.Thread(target=_read_err, daemon=True)
        t_out.start()
        t_err.start()

        stale_timed_out_ids: set[int] = set()

        def _wait_rpc_outcome(
            req_id: int,
            timeout: float,
            *,
            strict_id_match: bool = False,
        ) -> tuple[str, dict[str, Any] | None, str]:
            dl = time.monotonic() + max(0.05, float(timeout))
            while True:
                if should_stop and should_stop():
                    return "cancelled", None, ""
                rem = dl - time.monotonic()
                if rem <= 0:
                    stale_timed_out_ids.add(req_id)
                    return "timeout", None, f"等待响应超时（{float(timeout):.1f}s）"
                try:
                    m = msg_q.get(timeout=min(0.15, max(0.02, rem)))
                except queue.Empty:
                    if proc.poll() is not None:
                        try:
                            m = msg_q.get_nowait()
                        except queue.Empty:
                            return "disconnected", None, f"ACP 进程提前退出（exitCode={proc.returncode}）"
                    else:
                        continue
                if m is None:
                    return "disconnected", None, f"ACP 通道断开（exitCode={proc.returncode}）"
                if "method" in m:
                    continue
                resp_id = m.get("id")
                if not isinstance(resp_id, bool) and resp_id == req_id:
                    return "ok", m, ""
                if strict_id_match:
                    if isinstance(resp_id, int) and not isinstance(resp_id, bool) and resp_id in stale_timed_out_ids:
                        continue
                    return "id_mismatch", m, f"JSON-RPC 响应 ID 不匹配（期望 {req_id!r}，收到 {resp_id!r}）"

        # 1. initialize
        init_id = _send_rpc("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "modot-cli-hub", "title": "Modot CLI Hub", "version": "1.1.16"},
        })
        init_status, init_res, _ = _wait_rpc_outcome(init_id, _ACP_INIT_TIMEOUT_SEC)
        if init_status == "cancelled":
            return {
                "rc": -1,
                "stopped": True,
                "timedOut": False,
                "timeoutKind": "",
                "stderrLines": stderr_lines,
                "requestedModel": str(model or "").strip(),
                "confirmedModel": "",
                "modelSwitchStatus": "cancelled",
            }
        if init_status != "ok" or not isinstance(init_res, dict) or not isinstance(init_res.get("result"), dict):
            return None

        # 2. session/load (when resuming) or session/new
        sess_res_obj: dict[str, Any] | None = None
        acp_sid = ""
        if resume_session_id:
            load_id = _send_rpc("session/load", {
                "sessionId": resume_session_id,
                "cwd": cwd,
                "mcpServers": mcp_servers_param,
            })
            load_status, load_resp, _ = _wait_rpc_outcome(load_id, _ACP_SESSION_TIMEOUT_SEC)
            if load_status == "cancelled":
                return {
                    "rc": -1,
                    "stopped": True,
                    "timedOut": False,
                    "timeoutKind": "",
                    "stderrLines": stderr_lines,
                    "requestedModel": str(model or "").strip(),
                    "confirmedModel": "",
                    "modelSwitchStatus": "cancelled",
                }
            if (
                load_status == "ok"
                and isinstance(load_resp, dict)
                and isinstance(load_resp.get("result"), dict)
                and not load_resp.get("error")
            ):
                sess_res_obj = load_resp["result"]
                acp_sid = str(sess_res_obj.get("sessionId") or resume_session_id).strip()

        if not acp_sid:
            new_id = _send_rpc("session/new", {"cwd": cwd, "mcpServers": mcp_servers_param})
            new_status, new_resp, _ = _wait_rpc_outcome(new_id, _ACP_SESSION_TIMEOUT_SEC)
            if new_status == "cancelled":
                return {
                    "rc": -1,
                    "stopped": True,
                    "timedOut": False,
                    "timeoutKind": "",
                    "stderrLines": stderr_lines,
                    "requestedModel": str(model or "").strip(),
                    "confirmedModel": "",
                    "modelSwitchStatus": "cancelled",
                }
            if new_status != "ok" or not isinstance(new_resp, dict) or not isinstance(new_resp.get("result"), dict):
                return None
            sess_res_obj = new_resp["result"]
            acp_sid = str(sess_res_obj.get("sessionId") or "").strip()
            if not acp_sid:
                return None

        _emit_ir_to_state(state, ir_session(acp_sid))

        # 3. optional session/set_model (MUST validate receipt before sending session/prompt!)
        model_sel = _resolve_acp_model_selection(model, sess_res_obj or {})
        requested_model = str(model_sel["requestedModel"] or "")
        confirmed_model = str(model_sel["currentModel"] or "")
        target_mid = str(model_sel["targetModelId"] or "")
        model_switch_status = "already_selected" if (requested_model and not target_mid and confirmed_model) else "default"

        if target_mid:
            sm_id = _send_rpc("session/set_model", {"sessionId": acp_sid, "modelId": target_mid})
            sm_status, sm_resp, sm_detail = _wait_rpc_outcome(
                sm_id,
                _ACP_SET_MODEL_TIMEOUT_SEC,
                strict_id_match=True,
            )
            if sm_status == "cancelled":
                try:
                    _send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": acp_sid}})
                except Exception:
                    pass
                return {
                    "rc": -1,
                    "stopped": True,
                    "timedOut": False,
                    "timeoutKind": "",
                    "stderrLines": stderr_lines,
                    "requestedModel": requested_model,
                    "confirmedModel": confirmed_model,
                    "modelSwitchStatus": "cancelled",
                }
            if sm_status != "ok" or not isinstance(sm_resp, dict):
                err_msg = f"ACP 切换模型为「{target_mid}」失败（{sm_detail or sm_status}），已中止提交提示。"
                _emit_ir_to_state(state, ir_attention(err_msg, level="error"))
                return {
                    "rc": 1,
                    "stopped": False,
                    "timedOut": False,
                    "timeoutKind": "",
                    "code": "acp_set_model_failed",
                    "error": err_msg,
                    "stderrLines": stderr_lines,
                    "requestedModel": requested_model,
                    "confirmedModel": confirmed_model,
                    "modelSwitchStatus": sm_status,
                }
            if sm_resp.get("error"):
                err_obj = sm_resp["error"]
                emsg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj).strip() or "model switch rejected"
                err_msg = f"ACP 拒绝切换模型为「{target_mid}」：{emsg}（已中止提交提示）"
                _emit_ir_to_state(state, ir_attention(err_msg, level="error"))
                return {
                    "rc": 1,
                    "stopped": False,
                    "timedOut": False,
                    "timeoutKind": "",
                    "code": "acp_set_model_failed",
                    "error": err_msg,
                    "stderrLines": stderr_lines,
                    "requestedModel": requested_model,
                    "confirmedModel": confirmed_model,
                    "modelSwitchStatus": "rejected",
                }
            if "result" not in sm_resp:
                err_msg = f"ACP 切换模型为「{target_mid}」返回非法 JSON-RPC 响应（缺少 result/error），已中止提交提示。"
                _emit_ir_to_state(state, ir_attention(err_msg, level="error"))
                return {
                    "rc": 1,
                    "stopped": False,
                    "timedOut": False,
                    "timeoutKind": "",
                    "code": "acp_set_model_failed",
                    "error": err_msg,
                    "stderrLines": stderr_lines,
                    "requestedModel": requested_model,
                    "confirmedModel": confirmed_model,
                    "modelSwitchStatus": "invalid_response",
                }
            ok_sm, confirmed_after, mismatch_err = _validate_acp_set_model_result(
                sm_resp.get("result"),
                target_mid,
                fallback_current=confirmed_model,
            )
            if not ok_sm:
                if confirmed_after:
                    confirmed_model = confirmed_after
                err_msg = f"ACP 切换模型为「{target_mid}」未生效：{mismatch_err}（已中止提交提示）"
                _emit_ir_to_state(state, ir_attention(err_msg, level="error"))
                return {
                    "rc": 1,
                    "stopped": False,
                    "timedOut": False,
                    "timeoutKind": "",
                    "code": "acp_set_model_failed",
                    "error": err_msg,
                    "stderrLines": stderr_lines,
                    "requestedModel": requested_model,
                    "confirmedModel": confirmed_model,
                    "modelSwitchStatus": "rejected",
                }
            confirmed_model = confirmed_after
            model_switch_status = "switched"

        state.usage_total["model"] = confirmed_model

        # 4. session/prompt
        prompt_id = _send_rpc("session/prompt", {
            "sessionId": acp_sid,
            "prompt": [{"type": "text", "text": prompt}],
        })
        state.touch_activity()

        seen_tool_args: dict[str, dict[str, Any]] = {}
        active_approval_threads: list[threading.Thread] = []
        cancel_ev = threading.Event()

        def _handle_permission_req(req_msg: dict[str, Any]) -> None:
            req_id = req_msg.get("id")
            params = req_msg.get("params") if isinstance(req_msg.get("params"), dict) else {}
            options = params.get("options") if isinstance(params.get("options"), list) else []
            fields = _extract_acp_tool_request_fields(params, engine_id, cwd)

            if is_modot_mcp_tool_name(fields["tool_name"], fields["args"]):
                outcome = _pick_acp_permission_outcome(options, "allow", False)
                try:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
                except Exception:
                    pass
                return

            wait_key = f"acp_appr:{req_id}"
            with state.lock:
                state.active_wait_steps.add(wait_key)
                state.wait_step_count += 1
            state.touch_activity()
            try:
                decision, granted_session = request_cli_tool_approval(
                    conversation_id=conversation_id,
                    run_id=run_id,
                    engine_id=engine_id,
                    tool_kind=fields["tool_kind"],
                    tool_name=fields["tool_name"],
                    title=fields["title"],
                    command=fields["command"],
                    path=fields["path"],
                    cwd=fields["cwd"],
                    reason=fields["reason"],
                    should_stop=lambda: bool(cancel_ev.is_set() or (should_stop and should_stop())),
                )
                outcome = _pick_acp_permission_outcome(options, decision, granted_session)
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": outcome}})
            except Exception:
                try:
                    _send({"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}})
                except Exception:
                    pass
            finally:
                with state.lock:
                    state.active_wait_steps.discard(wait_key)
                state.touch_activity()

        stopped = False
        timed_out = False
        timeout_kind = ""
        rc = -1

        while True:
            if should_stop and should_stop():
                stopped = True
                cancel_ev.set()
                try:
                    _send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": acp_sid}})
                except Exception:
                    pass
                break

            now_mono = time.monotonic()
            last_act, _, in_wait, _, _, _ = state.snapshot_timing()
            effective_idle = wait_limit if in_wait else idle_limit
            if (now_mono - started_at) > wall_limit:
                timed_out = True
                timeout_kind = "wall"
                cancel_ev.set()
                break
            if (now_mono - last_act) > effective_idle:
                timed_out = True
                timeout_kind = "wait" if in_wait else "idle"
                cancel_ev.set()
                break

            try:
                msg = msg_q.get(timeout=0.15)
            except queue.Empty:
                if proc.poll() is not None and msg_q.empty():
                    rc = int(proc.returncode if proc.returncode is not None else -1)
                    break
                continue

            if msg is None:
                rc = int(proc.returncode if proc.returncode is not None else -1)
                break

            state.touch_activity()
            if state.first_event_at is None:
                state.first_event_at = time.monotonic()

            # Server -> client bidirectional request (session/request_permission)
            if "method" in msg and "id" in msg:
                m_name = str(msg.get("method") or "")
                if m_name == "session/request_permission":
                    t_ap = threading.Thread(target=_handle_permission_req, args=(msg,), daemon=True)
                    t_ap.start()
                    active_approval_threads.append(t_ap)
                else:
                    try:
                        _send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": f"Unsupported ACP client method: {m_name}"},
                        })
                    except Exception:
                        pass
                continue

            # Response to session/prompt -> turn complete!
            if msg.get("id") == prompt_id and "method" not in msg:
                if msg.get("error"):
                    err_obj = msg["error"]
                    emsg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj)
                    _emit_ir_to_state(state, ir_attention(emsg, level="error"))
                    rc = 1
                else:
                    p_res = msg.get("result") if isinstance(msg.get("result"), dict) else {}
                    u_obj = p_res.get("usage") if isinstance(p_res.get("usage"), dict) else None
                    if u_obj:
                        _emit_ir_to_state(state, ir_usage(
                            input_tokens=int(u_obj.get("inputTokens") or 0),
                            output_tokens=int(u_obj.get("outputTokens") or 0),
                            cached_tokens=int(u_obj.get("cachedReadTokens") or u_obj.get("cachedInputTokens") or 0),
                            reasoning_tokens=int(u_obj.get("thoughtTokens") or u_obj.get("reasoningTokens") or 0),
                            is_cumulative=True,
                        ))
                    rc = 0
                state.got_terminal_result = True
                state.terminal_result_at = time.monotonic()
                state.terminal_result_error = rc != 0
                with state.lock:
                    state.active_wait_steps.clear()
                    state.has_async_background = False
                break

            # Notifications (session/update)
            if msg.get("method") == "session/update":
                for ev in _translate_acp_update_to_ir(engine_id, msg, seen_tool_args):
                    _emit_ir_to_state(state, ev)

        cancel_ev.set()
        for t_ap in active_approval_threads:
            t_ap.join(timeout=0.3)

        return {
            "rc": rc,
            "stopped": stopped,
            "timedOut": timed_out,
            "timeoutKind": timeout_kind,
            "stderrLines": stderr_lines,
            "requestedModel": requested_model,
            "confirmedModel": confirmed_model,
            "modelSwitchStatus": model_switch_status,
        }
    except OverlayWaitStopped as exc:
        return {"rc": -1, "stopped": not exc.timed_out, "timedOut": exc.timed_out,
                "timeoutKind": "wall" if exc.timed_out else "", "stderrLines": [str(exc)]}
    finally:
        if proc is not None:
            try:
                _kill_process_tree(proc)
            except Exception:
                pass
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            # The readers own their pipes even after the bounded joins expire.
            for reader, pipe, timeout in ((t_out, proc.stdout, 0.4), (t_err, proc.stderr, 0.3)):
                if reader is not None and reader.ident is not None:
                    reader.join(timeout=timeout)
                elif pipe is not None:
                    _close_pipe(pipe)
        for hk in cleanup_hooks:
            try:
                hk()
            except Exception:
                pass
        for tf in temp_files:
            try:
                tf.unlink(missing_ok=True)
            except OSError:
                pass
