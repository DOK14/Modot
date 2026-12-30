#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GitHub Copilot 独立 CLI 薄适配器（`copilot -p --output-format json --reasoning-effort --additional-mcp-config`）。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import uuid
from typing import Any, Callable

from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _classify_tool_kind, _human_tool_title,
    _wrap_windows_argv, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)

_COPILOT_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


class CopilotAdapter(CliEngineAdapter):
    """GitHub Copilot 官方独立 CLI（`copilot`；支持 JSONL 流式输出、--reasoning-effort 与 --additional-mcp-config）。"""

    engine_id = "copilot"
    ALIASES: tuple[str, ...] = ("github-copilot", "gh-copilot")
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="stream_json",
        supports_acp=False,
        warm_pool_kind="none",
        supports_quota_probe=False,
        supports_account_switch=True,
        prompt_delivery_style="copilot",
        terminal_event_style="data_envelope_result",
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "copilot_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+(?:github\s+)?copilot\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:option|flag)\s+['\"`]?(?:--reasoning-effort|--additional-mcp-config|--output-format)['\"`]?",
            r"\bcopilot\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="GitHub Copilot CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "copilot_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bcopilot\s+login\b|\bbad\s+credentials\b",
            r"\bgithub\s+token\s+(?:has\s+)?expired\b|\bgh_token\b.{0,40}(?:missing|invalid|expired)",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|authentication|credentials)",
            reason="GitHub Copilot CLI 登录态或令牌已过期，请运行 copilot login",
        ),
        failure_rule(
            "copilot_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bpremium\s+requests?\s+(?:exhausted|limit\s+reached|exceeded)\b",
            r"\bno\s+active\s+copilot\s+subscription\b|\bcopilot\s+(?:seat|quota)\s+limit\b",
            reason="GitHub Copilot 高级请求配额或订阅已耗尽",
        ),
        failure_rule(
            "copilot_crash",
            FailureCategory.CRASH,
            r"\bjavascript\s+heap\s+out\s+of\s+memory\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="GitHub Copilot CLI 进程发生异常崩溃",
        ),
        failure_rule(
            "copilot_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\bsecondary\s+rate\s+limit\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b|\brate\s+limit\s+exceeded\b|\btoo\s+many\s+requests\b",
            reason="GitHub Copilot 上游触发速率限制（429）",
        ),
        failure_rule(
            "copilot_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bsocket\s+hang\s+up\b|\bservice\s+unavailable\b",
            r"\beconnreset\b|\bunexpected\s+eof\b",
            reason="GitHub Copilot 上游服务或网络连接瞬态波动",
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
        argv = [exe_path, "--output-format", "json"]
        if resume_session_id:
            argv.append(f"--resume={resume_session_id}")
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _COPILOT_VALID_EFFORTS:
            argv.extend(["--reasoning-effort", ef_clean])

        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--deny-tool", "write", "--deny-tool", "shell"])
        elif pm in {"workspace", "auto"}:
            argv.append("--allow-all-tools")
        elif pm == "full":
            argv.append("--allow-all")

        if mcp_bridge_cmd:
            mcp_cfg = {
                "mcpServers": {
                    "modot": {
                        "type": "local",
                        "command": mcp_bridge_cmd[0],
                        "args": list(mcp_bridge_cmd[1:]),
                        "env": dict(mcp_bridge_env or {}),
                        "tools": ["*"],
                    }
                }
            }
            tf = Path(tempfile.gettempdir()) / f"modot-copilot-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            if temp_files is not None:
                temp_files.append(tf)
            argv.extend(["--additional-mcp-config", str(tf)])

        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass

        # 短单行直接走 `-p`，长或多行提示词走 stdin 防 Windows 命令行截断
        if "\n" not in prompt and "\r" not in prompt and len(prompt) <= 4000:
            argv.extend(["-p", prompt])
            return _wrap_windows_argv(argv), None
        argv.extend(["-p", "-"])
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        events: list[dict[str, Any]] = []
        sid = obj.get("sessionId") or obj.get("session_id") or data.get("sessionId") or data.get("session_id")
        if sid:
            events.append(ir_session(str(sid)))
        if etype in {"session.start", "session.info", "system"}:
            return events
        if etype in {"assistant.reasoning_delta", "assistant.reasoning", "thinking", "reasoning"}:
            txt = data.get("deltaContent") or data.get("delta") or data.get("content") or data.get("text") or ""
            if txt:
                events.append(ir_thought(str(txt), delta=etype.endswith("_delta") or "delta" in data))
            return events
        if etype in {"assistant.message_delta", "assistant.message", "message"}:
            txt = data.get("deltaContent") or data.get("delta") or data.get("content") or data.get("text") or ""
            mid = str(data.get("messageId") or data.get("message_id") or data.get("id") or obj.get("messageId") or obj.get("id") or "").strip()
            is_delta = etype.endswith("_delta")
            is_snap = (not is_delta) and (bool(data.get("partial")) or str(data.get("mode") or "").strip().lower() == "snapshot")
            if txt:
                if is_delta:
                    self._streamed_text = True
                events.append(ir_message(
                    str(txt),
                    delta=is_delta,
                    message_id=mid,
                    mode=("delta" if is_delta else ("snapshot" if is_snap else "final")),
                    completed=(False if (is_delta or is_snap) else True),
                    stage=etype,
                    seq=data.get("seq"),
                ))
            return events
        if etype in {"tool.execution_start", "tool_use", "tool_call"}:
            tname = str(data.get("toolName") or data.get("name") or "tool")
            inp = data.get("arguments") or data.get("input")
            inp_dict = inp if isinstance(inp, dict) else None
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Copilot · "),
                kind=_classify_tool_kind(tname),
                state="running",
                detail=json.dumps(inp or "", ensure_ascii=False)[:1200],
                step_id=str(data.get("toolCallId") or data.get("id") or ""),
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype in {"tool.execution_complete", "tool_result"}:
            tname = str(data.get("toolName") or data.get("name") or "tool_result")
            res_v = data.get("result") or data.get("output") or ""
            events.append(ir_step(
                f"Copilot · {tname}",
                kind="tool",
                state="completed",
                detail=json.dumps(res_v, ensure_ascii=False)[:4000] if isinstance(res_v, (dict, list)) else str(res_v)[:4000],
                step_id=str(data.get("toolCallId") or data.get("id") or ""),
                ok=bool(data.get("success", True)) and not bool(data.get("error")),
                tool=tname,
            ))
            return events
        if etype in {"result", "session.idle", "turn.completed"}:
            txt = data.get("result") or data.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False, mode="final", completed=True, stage="turn_result"))
            usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=int(usage.get("inputTokens") or usage.get("input_tokens") or 0),
                    output_tokens=int(usage.get("outputTokens") or usage.get("output_tokens") or 0),
                    cached_tokens=int(usage.get("cachedTokens") or usage.get("cache_read_tokens") or 0),
                    model_id=str(data.get("model") or ""),
                    is_cumulative=True,
                ))
            if data.get("is_error") or data.get("error"):
                events.append(ir_attention(str(data.get("error") or "GitHub Copilot CLI 执行失败")))
            return events
        if etype == "error":
            events.append(ir_attention(str(data.get("message") or data.get("error") or "GitHub Copilot CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Copilot · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        m = str(model or "").strip().lower()
        if "gemini" in m or "claude" in m:
            return 200_000, "known_model"
        return 272_000, "known_model"
