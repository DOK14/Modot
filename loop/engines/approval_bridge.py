#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 CLI 双向审批桥接（方案 B）与无头拒绝报错清晰化（方案 A）。

将 Codex app-server（`requestApproval`）与 AGY / WorkBuddy ACP（`session/request_permission`）
发来的服务端审批请求，统一转发到 Modot 原生 `permissions.authorize()` 审批卡片
（支持「批准这一次 / 本会话允许 / 拒绝」以及等待期间实时升档放行），并在无头模式拒绝时
为不支持双向协议的 CLI（如 Grok 或降级单次模式）提供清晰可操作的中文提示。
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Callable

_ENGINE_LABELS: dict[str, str] = {
    "codex": "Codex",
    "agy": "AGY",
    "workbuddy": "WorkBuddy",
    "grok": "Grok",
    "claude": "Claude Code",
    "cursor": "Cursor CLI",
    "gemini": "Gemini CLI",
    "copilot": "GitHub Copilot CLI",
    "kimi": "Kimi Code CLI",
    "qwen": "Qwen Code CLI",
    "opencode": "OpenCode CLI",
    "qoder": "Qoder CLI",
}

_SCOPE_LABELS: dict[str, str] = {
    "command": "运行终端命令",
    "file_change": "修改文件",
    "tool": "调用工具",
}

_HEADLESS_DENY_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"headless run cannot ask for approval", re.I),
    re.compile(r"permission required:.*cannot ask for approval", re.I),
    re.compile(r"permission(?:\s+to\s+use\s+\S+)?\s+was\s+denied\s+in\s+non-interactive\s+mode", re.I),
    re.compile(r"required the\s+\"[^\"]+\"\s+permission\s+that\s+headless\s+mode\s+cannot\s+prompt", re.I),
)


def classify_cli_tool_category(tool_kind: str = "", tool_name: str = "") -> str:
    """归类外部 CLI 工具操作类型（command / file_change / tool），用于审批卡标题与本会话白名单范围。"""
    tk = str(tool_kind or "").strip().lower()
    tn = str(tool_name or "").strip().lower()
    if tk in {"command", "execute", "shell", "bash"} or tn in {
        "run_command", "run_in_terminal", "bash", "shell", "powershell", "exec", "exec_command", "commandexecution",
    }:
        return "command"
    if tk in {"file_change", "edit", "write", "patch", "delete"} or tn in {
        "write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content",
        "apply_patch", "filechange", "write", "edit", "str_replace", "create_file", "delete_file",
    }:
        return "file_change"
    return "tool"


def request_cli_tool_approval(
    *,
    conversation_id: str,
    run_id: str,
    engine_id: str,
    tool_kind: str = "tool",
    tool_name: str = "",
    title: str = "",
    command: str = "",
    path: str = "",
    cwd: str = "",
    reason: str = "",
    should_stop: Callable[[], bool] | None = None,
) -> tuple[str, bool]:
    """向 Modot 原生权限系统发起外部 CLI 工具审批并同步等待用户决定。

    返回 `(decision, granted_for_session)`:
      - `("allow", False)`  : 用户批准这一次
      - `("allow", True)`   : 用户点了「本会话允许」或命中会话白名单/切高档
      - `("deny", False)`   : 用户拒绝或审批过期（交回 CLI 软处理，不杀整轮）
      - `("cancel", False)` : 本轮被停止或权限被收紧撤销
    """
    from .. import permissions, workbench as W
    from ..tools import clear_stop, current_stop, reset_call, set_call, set_stop

    cid = str(conversation_id or "").strip()
    rid = str(run_id or "").strip()
    eid = str(engine_id or "cli").strip().lower()
    if not cid or not rid:
        return "deny", False

    engine_label = _ENGINE_LABELS.get(eid, eid.upper())
    category = classify_cli_tool_category(tool_kind, tool_name)
    scope_label = _SCOPE_LABELS.get(category, "调用工具")

    clean_cmd = str(command or "").strip()[:1200]
    clean_path = str(path or "").strip()[:500]
    clean_cwd = str(cwd or "").strip()[:500]
    clean_reason = str(reason or "").strip()[:400]
    clean_tool = str(tool_name or category).strip()[:120]
    clean_title = str(title or "").strip()[:180] or f"{engine_label} · {scope_label}"

    action: dict[str, Any] = {
        "kind": "cli-tool-approval",
        "engine": eid,
        "engineLabel": engine_label,
        "toolKind": category,
        "toolName": clean_tool,
        "title": clean_title,
        "summary": clean_title,
    }
    if clean_cmd:
        action["command"] = clean_cmd
    if clean_path:
        action["path"] = clean_path
    if clean_cwd:
        action["cwd"] = clean_cwd
    if clean_reason:
        action["reason"] = clean_reason

    session_scope = {
        "kind": "cli-tool",
        "target": f"{eid}:{category}",
        "label": f"{engine_label} · {scope_label}",
    }

    action_id = "cli_appr_" + uuid.uuid4().hex[:16]
    call_tok = set_call({
        "sessionId": cid,
        "runId": rid,
        "actionId": action_id,
        "tool": f"{eid}:{clean_tool}",
    })
    prev_stop = current_stop() if should_stop is not None else None
    if should_stop is not None:
        set_stop(should_stop)
    try:
        permissions.authorize(
            action,
            human_only=False,
            session_scope=session_scope,
        )
        # 检查是否授予了本会话白名单或用户在等待期间已升档为 auto/full
        granted_session = False
        try:
            if permissions.has_session_grant(cid, session_scope):
                granted_session = True
            else:
                prof_now = permissions.profile(cid)
                if str((prof_now or {}).get("mode") or "").lower() in {"auto", "full"}:
                    granted_session = True
        except Exception:
            granted_session = False
        return "allow", granted_session
    except W.Problem as exc:
        code = str(getattr(exc, "code", "") or "")
        if code in {"approval_revoked", "security_stopped"}:
            return "cancel", False
        return "deny", False
    except Exception:
        return "deny", False
    finally:
        if should_stop is not None:
            if prev_stop is not None:
                set_stop(prev_stop)
            else:
                clear_stop()
        reset_call(call_tok)


def is_modot_mcp_tool_name(tool_name: str, args: dict[str, Any] | None = None) -> bool:
    """判断外部 CLI 发起的权限请求是否针对 Modot 自身 Local MCP 工具（Modot 后端已有独立审批，避免重复弹窗）。"""
    tn = str(tool_name or "").strip().lower()
    if tn.startswith(("mcp__modot__", "modot_", "mcp(modot/", "modot:", "modot/")):
        return True
    if tn == "call_mcp_tool" and isinstance(args, dict):
        srv = str(args.get("ServerName") or args.get("server_name") or args.get("server") or "").strip().lower()
        t_inner = str(args.get("ToolName") or args.get("tool_name") or "").strip().lower()
        if srv == "modot" or t_inner.startswith("modot_"):
            return True
    return False


def format_headless_permission_error(engine_id: str, raw_text: str) -> str:
    """识别无头 CLI 权限拒绝日志，转为清晰可操作的中文引导文案（方案 A）。"""
    txt = str(raw_text or "").strip()
    if not txt:
        return ""
    if not any(pat.search(txt) for pat in _HEADLESS_DENY_PATTERNS):
        return ""
    eid = str(engine_id or "").strip().lower()
    label = _ENGINE_LABELS.get(eid, eid.upper() or "外部 CLI")
    if eid == "grok":
        return (
            "Grok CLI 在「请求批准」无头模式下无法弹出逐次确认，本次写入或命令执行已被官方 CLI 自动拒绝；"
            "请将该会话切换为「帮我批准」或「完全访问权限」后重试（或改用 Codex / AGY / WorkBuddy 体验 Modot 审批卡）。"
        )
    return (
        f"{label} 在当前权限档位下被拒绝执行动作（无头模式无法弹出终端确认）；"
        "请将该会话切换为「帮我批准」或「完全访问权限」后重试。"
    )
