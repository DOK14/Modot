#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Alibaba Qwen Code CLI 薄适配器（`qwen --output-format stream-json --include-partial-messages --approval-mode`）。"""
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

_QWEN_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


class QwenAdapter(CliEngineAdapter):
    """阿里通义官方开源 Qwen Code CLI（`qwen`；支持 stream-json、approval-mode 与 `.qwen/settings.json` 临时 MCP / reasoningEffort 注入）。"""

    engine_id = "qwen"
    ALIASES: tuple[str, ...] = ("qwen-code",)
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
            "qwen_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+qwen(?:\s+code)?\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:option|argument|flag)\s+['\"`]?(?:--include-partial-messages|--approval-mode|--output-format)['\"`]?",
            r"\bqwen(?:\s+code)?\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Qwen Code CLI 版本过低，请升级 @qwen-code/qwen-code",
        ),
        failure_rule(
            "qwen_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bdashscope_api_key\b.{0,40}(?:missing|invalid|expired|not\s+set)",
            r"\binvalidapikey\b|\bqwen\s+oauth\s+token\s+(?:has\s+)?expired\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|invalid|authentication)",
            reason="Qwen Code CLI 登录态或 DashScope API Key 已失效",
        ),
        failure_rule(
            "qwen_quota_exhausted",
            FailureCategory.QUOTA,
            r"\barrearage\b|\ballocationquota\.freetieronly\b",
            r"\bcoding\s+plan\s+quota\s+(?:exhausted|exceeded)\b|\binsufficient_quota\b",
            reason="Qwen / 百炼账户欠费或 Coding Plan 配额已耗尽",
        ),
        failure_rule(
            "qwen_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Qwen Code CLI 进程发生崩溃或内存耗尽",
        ),
        failure_rule(
            "qwen_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\bthrottling\.ratequota\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b|\btoo\s+many\s+requests\b|\brate\s+limit\b",
            reason="Qwen / DashScope 上游触发限流（429 / Throttling.RateQuota）",
        ),
        failure_rule(
            "qwen_transient",
            FailureCategory.TRANSIENT,
            r"\binternalerror\.algo\b",
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\beconnreset\b|\bunexpected\s+eof\b|\bservice\s+unavailable\b",
            reason="Qwen 上游服务端或网络连接瞬态波动",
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
        argv = [exe_path, "--output-format", "stream-json", "--include-partial-messages"]
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])

        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--approval-mode", "plan"])
        elif pm == "ask":
            argv.extend(["--approval-mode", "default"])
        elif pm in {"workspace", "auto"}:
            argv.extend(["--approval-mode", "auto"])
        elif pm == "full":
            argv.extend(["--approval-mode", "yolo"])

        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--include-directories", str(ed_path)])
            except OSError:
                pass

        # Qwen Code CLI 通过 `.qwen/settings.json` 挂载项目级 MCP 与 model.reasoningEffort
        overlay: dict[str, Any] = {}
        if mcp_bridge_cmd:
            overlay["mcpServers"] = {
                "modot": {
                    "command": mcp_bridge_cmd[0],
                    "args": list(mcp_bridge_cmd[1:]),
                    "env": dict(mcp_bridge_env or {}),
                    "trust": True,
                }
            }
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _QWEN_VALID_EFFORTS:
            overlay["_modotEphemeral"] = True
            overlay["model"] = {"reasoningEffort": ef_clean}
        if overlay and cwd:
            hook = prepare_workspace_json_overlay(
                cwd,
                ".qwen/settings.json",
                overlay,
                exclude_patterns=(".qwen/settings.json",),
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
        if etype in {"thought", "thinking", "reasoning"}:
            txt = obj.get("content") or obj.get("text") or obj.get("delta") or ""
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
                            _human_tool_title(tname, inp, prefix="Qwen · "),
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
                            "Qwen · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
            return events
        if etype == "message":
            if str(obj.get("role") or "assistant").lower() == "user":
                return events
            txt = obj.get("content") or obj.get("text") or ""
            if txt:
                is_delta = bool(obj.get("delta"))
                if is_delta:
                    self._streamed_text = True
                events.append(ir_message(str(txt), delta=is_delta))
            return events
        if etype == "tool_use":
            tname = str(obj.get("tool_name") or obj.get("name") or "tool")
            inp = obj.get("parameters") or obj.get("input")
            inp_dict = inp if isinstance(inp, dict) else None
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Qwen · "),
                kind=_classify_tool_kind(tname),
                state="running",
                detail=json.dumps(inp or "", ensure_ascii=False)[:1200],
                step_id=str(obj.get("tool_id") or obj.get("id") or ""),
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype == "tool_result":
            self._streamed_thinking = False
            out_v = obj.get("output") or obj.get("result") or ""
            events.append(ir_step(
                "Qwen · 工具回执",
                kind="tool",
                state="completed",
                detail=json.dumps(out_v, ensure_ascii=False)[:4000] if isinstance(out_v, (dict, list)) else str(out_v)[:4000],
                step_id=str(obj.get("tool_id") or obj.get("id") or ""),
                ok=(str(obj.get("status") or "").lower() != "error" and not bool(obj.get("is_error") or obj.get("error"))),
                tool="tool_result",
            ))
            return events
        if etype == "result":
            txt = obj.get("result") or obj.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else (obj.get("stats") if isinstance(obj.get("stats"), dict) else None)
            if usage:
                events.append(ir_usage(
                    input_tokens=int(usage.get("input_tokens") or usage.get("total_input_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or usage.get("total_output_tokens") or 0),
                    cached_tokens=int(usage.get("cache_read_input_tokens") or usage.get("cached") or 0),
                    model_id=str(obj.get("model") or ""),
                    is_cumulative=True,
                ))
            if obj.get("is_error") or obj.get("error"):
                events.append(ir_attention(str(obj.get("error") or "Qwen Code CLI 执行失败")))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("message") or obj.get("error") or "Qwen Code CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Qwen · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        return [exe_path]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        return 256_000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        out = [dict(m) for m in _DEFAULT_MODELS["qwen"]]
        sfile = Path.home() / ".qwen" / "settings.json"
        if sfile.is_file():
            try:
                raw = json.loads(sfile.read_text(encoding="utf-8", errors="replace"))
                if isinstance(raw, dict):
                    m_cfg = raw.get("model")
                    cfg_model = str(m_cfg.get("name") if isinstance(m_cfg, dict) else (m_cfg or "")).strip()
                    cfg_effort = str(m_cfg.get("reasoningEffort") if isinstance(m_cfg, dict) else "").strip().lower()
                    if out and out[0]["id"] == "":
                        if cfg_model:
                            out[0]["label"] = f"跟随 Qwen Code 默认（{cfg_model}）"
                        if cfg_effort in _QWEN_VALID_EFFORTS:
                            out[0]["defaultEffort"] = cfg_effort
                    if cfg_model and not any(x["id"] == cfg_model for x in out):
                        out.insert(1, {"id": cfg_model, "label": cfg_model})
            except (OSError, ValueError):
                pass
        return out
