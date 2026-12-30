#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google 开源 Gemini CLI 薄适配器（`gemini --output-format stream-json` + `.gemini/settings.json` 临时 MCP 与 thinkingLevel 注入）。"""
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

_GEMINI_VALID_EFFORTS = frozenset({"minimal", "low", "medium", "high"})


class GeminiAdapter(CliEngineAdapter):
    """Google 官方开源 Gemini CLI（`@google/gemini-cli`；支持 stream-json、approval-mode 与临时 thinkingLevel 注入）。"""

    engine_id = "gemini"
    ALIASES: tuple[str, ...] = ("gemini-cli",)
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
            "gemini_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+gemini\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:option|argument|flag)\s+['\"`]?(?:--approval-mode|--output-format|--include-directories)['\"`]?",
            r"\bgemini\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Gemini CLI 版本过低，请升级 @google/gemini-cli",
        ),
        failure_rule(
            "gemini_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bapi_key_invalid\b",
            r"\bgemini_api_key\b.{0,40}(?:missing|invalid|expired|not\s+set)",
            r"\boauth\s+credentials?\s+(?:have\s+)?expired\b|\bunauthenticated\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|unauthenticated|invalid)",
            reason="Gemini CLI 认证已失效，请重新完成 Google 登录或更新 GEMINI_API_KEY",
        ),
        failure_rule(
            "gemini_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bdaily\s+quota\s+(?:exceeded|exhausted)\b",
            r"\bfree\s+tier\s+quota\s+(?:exceeded|exhausted)\b",
            r"\bmonthly\s+spending\s+cap\b|\bbilling\s+account\b",
            reason="Gemini CLI 免费额度或计费配额已耗尽",
        ),
        failure_rule(
            "gemini_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Gemini CLI 进程发生崩溃或内存耗尽",
        ),
        failure_rule(
            "gemini_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\bratelimitexceeded\b|\bresource_exhausted\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b|\btoo\s+many\s+requests\b",
            reason="Google Gemini API 触发速率限制（429 / RESOURCE_EXHAUSTED）",
        ),
        failure_rule(
            "gemini_transient",
            FailureCategory.TRANSIENT,
            r"\bmodel\s+is\s+overloaded\b|\bstatus\s*[:=]\s*unavailable\b",
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\beconnreset\b|\bunexpected\s+eof\b|\bservice\s+unavailable\b",
            reason="Gemini API 服务端过载或网络连接瞬态波动",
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
        argv = [exe_path, "--output-format", "stream-json"]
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
            argv.extend(["--approval-mode", "auto_edit"])
        elif pm == "full":
            argv.extend(["--approval-mode", "yolo"])

        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--include-directories", str(ed_path)])
            except OSError:
                pass

        # Gemini CLI 通过 `.gemini/settings.json` 加载项目级 MCP 与 modelConfigs.thinkingConfig.thinkingLevel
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
        if ef_clean in _GEMINI_VALID_EFFORTS:
            overlay["_modotEphemeral"] = True
            target_alias = m_clean or "default"
            overlay["modelConfigs"] = {
                "customAliases": {
                    target_alias: {
                        "modelConfig": {
                            "generateContentConfig": {
                                "thinkingConfig": {
                                    "thinkingLevel": ef_clean,
                                }
                            }
                        }
                    }
                }
            }
        if overlay and cwd:
            hook = prepare_workspace_json_overlay(
                cwd,
                ".gemini/settings.json",
                overlay,
                exclude_patterns=(".gemini/settings.json",),
            )
            if hook is not None and cleanup_hooks is not None:
                cleanup_hooks.append(hook)

        # Gemini CLI 支持经 stdin 读取 headless prompt（避免 Windows gemini.cmd 多行截断）
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "init":
            return events
        if etype in {"thought", "thinking", "reasoning"}:
            txt = obj.get("content") or obj.get("text") or obj.get("delta") or ""
            if txt:
                events.append(ir_thought(str(txt), delta=bool(obj.get("delta"))))
            return events
        if etype == "message":
            role = str(obj.get("role") or "assistant").lower()
            if role == "user":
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
            inp = obj.get("parameters") or obj.get("input") or obj.get("args")
            inp_dict = inp if isinstance(inp, dict) else None
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Gemini · "),
                kind=_classify_tool_kind(tname),
                state="running",
                detail=json.dumps(inp or "", ensure_ascii=False)[:1200],
                step_id=str(obj.get("tool_id") or obj.get("id") or ""),
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype == "tool_result":
            out_v = obj.get("output") or obj.get("result") or ""
            status = str(obj.get("status") or "").lower()
            events.append(ir_step(
                "Gemini · 工具回执",
                kind="tool",
                state="completed",
                detail=json.dumps(out_v, ensure_ascii=False)[:4000] if isinstance(out_v, (dict, list)) else str(out_v)[:4000],
                step_id=str(obj.get("tool_id") or obj.get("id") or ""),
                ok=(status != "error" and not bool(obj.get("is_error") or obj.get("error"))),
                tool="tool_result",
            ))
            return events
        if etype == "result":
            stats = obj.get("stats") if isinstance(obj.get("stats"), dict) else {}
            in_tok = int(stats.get("input_tokens") or stats.get("total_input_tokens") or 0)
            out_tok = int(stats.get("output_tokens") or stats.get("total_output_tokens") or 0)
            cached = int(stats.get("cached") or stats.get("cached_tokens") or 0)
            if in_tok or out_tok:
                events.append(ir_usage(
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    cached_tokens=cached,
                    model_id=str(obj.get("model") or ""),
                    is_cumulative=True,
                ))
            status = str(obj.get("status") or "").lower()
            if status == "error" or obj.get("error"):
                events.append(ir_attention(str(obj.get("error") or "Gemini CLI 执行失败")))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("message") or obj.get("error") or "Gemini CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Gemini · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        return [exe_path]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        return 1_000_000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        out = [dict(m) for m in _DEFAULT_MODELS["gemini"]]
        sfile = Path.home() / ".gemini" / "settings.json"
        if sfile.is_file():
            try:
                raw = json.loads(sfile.read_text(encoding="utf-8", errors="replace"))
                m_cfg = raw.get("model") if isinstance(raw, dict) else None
                cfg_model = str(m_cfg.get("name") if isinstance(m_cfg, dict) else (m_cfg or "")).strip()
                if cfg_model and out and out[0]["id"] == "":
                    out[0]["label"] = f"跟随 Gemini CLI 默认（{cfg_model}）"
                    if not any(x["id"] == cfg_model for x in out):
                        out.insert(1, {"id": cfg_model, "label": cfg_model})
            except (OSError, ValueError):
                pass
        return out
