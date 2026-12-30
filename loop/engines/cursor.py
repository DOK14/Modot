#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cursor Agent CLI 薄适配器（`agent` / `cursor-agent -p --trust --output-format stream-json`）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Callable

from .agy import prepare_workspace_json_overlay
from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _ce_attr, _classify_tool_kind,
    _human_tool_title, _run_quick_cmd, _unwrap_nested_tool_call,
    _wrap_windows_argv, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)


class CursorAdapter(CliEngineAdapter):
    """Cursor 官方 Agent CLI（`agent` / `cursor-agent`；支持无头 stream-json、.cursor/mcp.json 清理与 --list-models）。"""

    engine_id = "cursor"
    ALIASES: tuple[str, ...] = ("cursor-agent", "cursor-cli")
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="stream_json",
        supports_acp=False,
        warm_pool_kind="none",
        supports_quota_probe=False,
        supports_account_switch=True,
        prompt_delivery_style="stream_json",
        terminal_event_style="stream_json_result",
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "cursor_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+cursor(?:\s+agent)?\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:option|flag)\s+['\"`]?(?:--output-format|--approve-mcps|--trust)['\"`]?",
            r"\bcursor(?:-agent)?\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Cursor Agent CLI 版本过低，请升级官方 Cursor CLI",
        ),
        failure_rule(
            "cursor_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\b(?:agent|cursor-agent)\s+login\b",
            r"\bnot\s+logged\s+in\b|\bsession\s+expired\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|authentication|expired)",
            reason="Cursor CLI 登录态已过期，请运行 agent login 重新登录",
        ),
        failure_rule(
            "cursor_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bfast\s+requests?\s+(?:exhausted|limit\s+reached)\b",
            r"\busage\s+limit\s+(?:reached|exceeded)\b|\bspending\s+cap\b|\bplan\s+limit\s+reached\b",
            reason="Cursor 订阅快速请求或消费上限已耗尽",
        ),
        failure_rule(
            "cursor_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Cursor CLI 进程发生异常崩溃",
        ),
        failure_rule(
            "cursor_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\btoo\s+many\s+requests\b|\brate\s+limit\b",
            reason="Cursor 上游触发速率限制（429）",
        ),
        failure_rule(
            "cursor_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bupstream\s+unavailable\b|\bsocket\s+hang\s+up\b",
            r"\beconnreset\b|\bunexpected\s+eof\b",
            reason="Cursor 上游服务或网络连接瞬态波动",
        ),
    )

    def __init__(self) -> None:
        self._streamed_text = False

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
        self._streamed_text = False
        argv = [exe_path, "-p", "--trust", "--output-format", "stream-json"]
        if resume_session_id:
            argv.append(f"--resume={resume_session_id}")
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])

        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--mode", "plan"])
        elif pm == "ask":
            argv.extend(["--mode", "ask"])
        elif pm in {"workspace", "auto", "full"}:
            argv.append("--force")

        if mcp_bridge_cmd and cwd:
            hook = prepare_workspace_json_overlay(
                cwd,
                ".cursor/mcp.json",
                {
                    "mcpServers": {
                        "modot": {
                            "command": mcp_bridge_cmd[0],
                            "args": list(mcp_bridge_cmd[1:]),
                            "env": dict(mcp_bridge_env or {}),
                        }
                    }
                },
                exclude_patterns=(".cursor/mcp.json",),
            )
            if hook is not None and cleanup_hooks is not None:
                cleanup_hooks.append(hook)
            argv.append("--approve-mcps")

        # 通过 stdin 传递多行 prompt，避免 Windows .cmd 在换行处截断
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        subtype = str(obj.get("subtype") or "").strip().lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId") or obj.get("chat_id")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "system":
            return events
        if etype in {"thinking", "thought", "reasoning"}:
            txt = obj.get("text") or obj.get("delta") or obj.get("thinking") or ""
            if txt:
                events.append(ir_thought(str(txt), delta=(subtype == "delta" or "delta" in obj)))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking"):
                        events.append(ir_thought(str(blk["thinking"]), delta=False))
                    elif bt == "text" and blk.get("text"):
                        is_partial = bool(obj.get("timestamp_ms") or subtype == "delta")
                        if is_partial:
                            self._streamed_text = True
                        events.append(ir_message(str(blk["text"]), delta=is_partial))
                    elif bt == "tool_use":
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="Cursor · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(inp or "", ensure_ascii=False)[:1200],
                            step_id=str(blk.get("id") or ""),
                            tool=tname,
                            args=inp,
                        ))
                if events:
                    return events
        if etype == "user" and isinstance(obj.get("message"), dict):
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "Cursor · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
            return events
        if etype in {"tool_call", "tool_use", "tool_result"}:
            parsed_tc = _unwrap_nested_tool_call(obj, etype=etype, subtype=subtype, max_detail_chars=2000)
            tname = parsed_tc["tool"]
            inp_dict = parsed_tc["args"]
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Cursor · "),
                kind=_classify_tool_kind(tname),
                state=parsed_tc["state"],
                detail=parsed_tc["detail"],
                step_id=parsed_tc["step_id"],
                ok=parsed_tc["ok"],
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype == "result":
            txt = obj.get("result") or obj.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False))
            if obj.get("is_error"):
                events.append(ir_attention(str(obj.get("error") or txt or "Cursor CLI 执行失败")))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=int(usage.get("input_tokens") or usage.get("inputTokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or usage.get("outputTokens") or 0),
                    cached_tokens=int(usage.get("cache_read_tokens") or usage.get("cachedTokens") or 0),
                    model_id=str(obj.get("model") or ""),
                    is_cumulative=True,
                ))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "Cursor CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Cursor · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "status"]), exe_path=exe_path, timeout=8.0)
        text = (out or err or "").strip()
        low = text.lower()
        if rc == 0 and text:
            if "not logged in" in low or "unauthenticated" in low:
                return {"authenticated": False, "source": "cursor_status", "detail": text[:200]}
            return {"authenticated": True, "source": "cursor_status", "detail": text[:200]}
        if rc in (1, 2):
            return {"authenticated": False, "source": "cursor_status", "detail": text[:200] or "尚未登录"}
        return None

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        fallback = [dict(m) for m in _DEFAULT_MODELS["cursor"]]
        if not exe_path:
            return fallback
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, _ = run_cmd(_wrap_windows_argv([exe_path, "--list-models"]), exe_path=exe_path, timeout=10.0)
        if rc != 0 or not out.strip():
            return fallback
        found: list[dict[str, Any]] = [{"id": "", "label": "跟随 Cursor 默认模型"}]
        seen: set[str] = {""}
        for ln in out.splitlines():
            s = ln.strip()
            if not s or s.lower().startswith(("available", "model", "---", "===")):
                continue
            cleaned = re.sub(r"^[*•▸\-\s]+", "", s)
            parts = re.split(r"\s+[-—]\s+|\s{2,}|\t", cleaned, maxsplit=1)
            mid = parts[0].strip()
            if not mid or mid in seen or len(mid) > 80 or " " in mid:
                continue
            seen.add(mid)
            label = f"{mid} ({parts[1].strip()})" if len(parts) > 1 and parts[1].strip() else mid
            found.append({"id": mid, "label": label[:80]})
        return found if len(found) > 1 else fallback

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        if not exe_path:
            return []
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, _ = run_cmd(_wrap_windows_argv([exe_path, "ls"]), exe_path=exe_path, timeout=8.0)
        if rc != 0 or not out.strip():
            return []
        rows: list[dict[str, Any]] = []
        for ln in out.splitlines():
            s = ln.strip()
            if not s or s.lower().startswith(("id ", "session", "chat", "---", "no ")):
                continue
            parts = re.split(r"\s{2,}|\t|\|", s)
            if parts and len(parts[0].strip()) >= 6:
                sid = parts[0].strip()
                title = parts[1].strip() if len(parts) >= 2 else sid
                rows.append({
                    "id": sid,
                    "engine": "cursor",
                    "title": title[:100],
                    "cwd": cwd or "",
                    "updatedAt": parts[2].strip() if len(parts) >= 3 else "",
                    "source": "cursor_ls",
                })
                if len(rows) >= limit:
                    break
        return rows
