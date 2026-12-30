#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Alibaba Qoder CLI 薄适配器（原 iFlow CLI 官方继任版；`qodercli --print --output-format stream-json --model --yolo`）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .agy import prepare_workspace_json_overlay
from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _classify_tool_kind, _human_tool_title,
    _wrap_windows_argv, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)


class QoderAdapter(CliEngineAdapter):
    """阿里官方 Qoder CLI（`qodercli`；支持无头 stream-json、efficient/performance/ultimate 档位、--resume 与 `.mcp.json` 临时 MCP 注入）。"""

    engine_id = "qoder"
    ALIASES: tuple[str, ...] = ("qodercli", "iflow")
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
            "qoder_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+qoder(?:cli)?\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:option|flag)\s+['\"`]?(?:--output-format|--yolo|--print)['\"`]?",
            r"\bqodercli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Qoder CLI 版本过低，请升级 @qoder-ai/qodercli",
        ),
        failure_rule(
            "qoder_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bqoder(?:cli)?\s+login\b|\bqoder\s+session\s+expired\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|authentication|expired)",
            reason="Qoder CLI 登录态已过期，请重新登录 qodercli",
        ),
        failure_rule(
            "qoder_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bqoder\s+quota\s+(?:exhausted|exceeded)\b",
            r"\binsufficient_quota\b|\bplan\s+limit\s+reached\b|\bbilling\b",
            reason="Qoder CLI 账户配额已耗尽",
        ),
        failure_rule(
            "qoder_crash",
            FailureCategory.CRASH,
            r"\bpanic:\s*runtime\s+error\b|\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Qoder CLI 进程发生致命崩溃",
        ),
        failure_rule(
            "qoder_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\btoo\s+many\s+requests\b|\brate\s+limit\s+exceeded\b|\bthrottling\b",
            reason="Qoder 上游触发速率限制（429）",
        ),
        failure_rule(
            "qoder_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bservice\s+temporarily\s+unavailable\b",
            r"\beconnreset\b|\bunexpected\s+eof\b",
            reason="Qoder 上游服务或网络连接瞬态波动",
        ),
    )

    def __init__(self) -> None:
        self._streamed_thinking = False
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
        self._streamed_thinking = False
        self._streamed_text = False
        argv = [exe_path, "--print", "--output-format", "stream-json"]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])

        pm = str(permission_mode or "workspace").lower()
        if pm in {"workspace", "auto", "full"}:
            argv.append("--yolo")

        if mcp_bridge_cmd and cwd:
            hook = prepare_workspace_json_overlay(
                cwd,
                ".mcp.json",
                {
                    "mcpServers": {
                        "modot": {
                            "command": mcp_bridge_cmd[0],
                            "args": list(mcp_bridge_cmd[1:]),
                            "env": dict(mcp_bridge_env or {}),
                        }
                    }
                },
                exclude_patterns=(".mcp.json",),
            )
            if hook is not None and cleanup_hooks is not None:
                cleanup_hooks.append(hook)

        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype in {"system", "init"}:
            return events
        if etype == "stream_event" and isinstance(obj.get("event"), dict):
            se = obj["event"]
            if str(se.get("type") or "").lower() == "content_block_delta" and isinstance(se.get("delta"), dict):
                d = se["delta"]
                dt = str(d.get("type") or "").lower()
                if dt == "thinking_delta" and d.get("thinking"):
                    self._streamed_thinking = True
                    events.append(ir_thought(str(d["thinking"]), delta=True))
                elif dt == "text_delta" and d.get("text"):
                    self._streamed_text = True
                    events.append(ir_message(str(d["text"]), delta=True))
            return events
        if etype in {"thinking", "thought", "reasoning"}:
            txt = obj.get("text") or obj.get("delta") or obj.get("content") or ""
            if txt:
                self._streamed_thinking = True
                events.append(ir_thought(str(txt), delta=bool(obj.get("delta"))))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking") and not self._streamed_thinking:
                        events.append(ir_thought(str(blk["thinking"]), delta=False))
                    elif bt == "text" and blk.get("text"):
                        events.append(ir_message(str(blk["text"]), delta=False))
                    elif bt == "tool_use":
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="Qoder · "),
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
            self._streamed_thinking = False
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "Qoder · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
            return events
        if etype in {"tool_use", "tool_call", "tool_result"}:
            subtype = str(obj.get("subtype") or "").strip().lower()
            status_low = str(obj.get("status") or "").strip().lower()
            tname = str(obj.get("name") or obj.get("tool") or etype)
            inp = obj.get("input") if "input" in obj else obj.get("arguments")
            if isinstance(inp, str):
                try:
                    inp = json.loads(inp)
                except ValueError:
                    pass
            inp_dict = inp if isinstance(inp, dict) else None
            done = (
                etype == "tool_result"
                or subtype in {"completed", "failed", "done", "error"}
                or status_low in {"completed", "failed", "done", "error"}
            )
            ok_flag = not bool(
                obj.get("is_error")
                or obj.get("error")
                or subtype in {"failed", "error"}
                or status_low in {"failed", "error"}
            )
            if done:
                self._streamed_thinking = False
            detail_raw = (
                obj.get("output") or obj.get("result") or obj.get("error") or inp or ""
                if done
                else (inp or obj.get("output") or "")
            )
            detail_txt = (
                json.dumps(detail_raw, ensure_ascii=False)[:2000]
                if isinstance(detail_raw, (dict, list))
                else str(detail_raw)[:2000]
            )
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Qoder · "),
                kind=_classify_tool_kind(tname),
                state=("completed" if ok_flag else "failed") if done else "running",
                detail=detail_txt,
                step_id=str(obj.get("id") or obj.get("call_id") or obj.get("tool_call_id") or obj.get("tool_use_id") or ""),
                ok=ok_flag,
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype in {"message", "text"}:
            txt = obj.get("delta") or obj.get("text") or obj.get("content") or ""
            if txt:
                is_delta = ("delta" in obj) or (etype == "text")
                if is_delta:
                    self._streamed_text = True
                events.append(ir_message(str(txt), delta=is_delta))
            return events
        if etype == "result":
            txt = obj.get("result") or obj.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=int(usage.get("input_tokens") or usage.get("inputTokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or usage.get("outputTokens") or 0),
                    cached_tokens=int(usage.get("cache_read_input_tokens") or usage.get("cachedTokens") or 0),
                    model_id=str(obj.get("model") or ""),
                    is_cumulative=True,
                ))
            if obj.get("is_error") or obj.get("error"):
                events.append(ir_attention(str(obj.get("error") or "Qoder CLI 执行失败")))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "Qoder CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Qoder · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        return [exe_path]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        return 256_000, "known_model"
