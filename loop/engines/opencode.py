#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenCode 开源 CLI 薄适配器（`opencode run --format json --model --variant --session` + `OPENCODE_CONFIG_CONTENT` 零污染 MCP 注入）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any, Callable

from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _ce_attr, _classify_tool_kind,
    _human_tool_title, _run_quick_cmd, _wrap_windows_argv, failure_rule,
    ir_attention, ir_message, ir_session, ir_step, ir_thought, ir_usage,
)

_OPENCODE_VALID_VARIANTS = frozenset({"minimal", "low", "medium", "high", "xhigh", "max"})


class OpenCodeAdapter(CliEngineAdapter):
    """开源模型无关 OpenCode CLI（`opencode`；通过 `OPENCODE_CONFIG_CONTENT` 无文件污染注入 Modot MCP 与权限策略）。"""

    engine_id = "opencode"
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="cli_oneshot",
        supports_acp=False,
        warm_pool_kind="none",
        supports_quota_probe=False,
        supports_account_switch=True,
        prompt_delivery_style="generic",
        terminal_event_style="generic_result",
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "opencode_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+opencode\s+(?:cli\s+)?version\b",
            r"\bunknown\s+(?:flag|option)\s+['\"`]?(?:--variant|--format|--session)['\"`]?",
            r"\bopencode\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="OpenCode CLI 版本过低，请升级 opencode-ai",
        ),
        failure_rule(
            "opencode_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bopencode\s+auth\s+login\b",
            r"\bprovider\s+auth(?:entication)?\s+(?:expired|failed|missing)\b",
            r"\binvalid_api_key\b|(?:^|\b)401\b.{0,40}(?:unauthorized|invalid)",
            reason="OpenCode 提供商凭据已失效，请运行 opencode auth login",
        ),
        failure_rule(
            "opencode_quota_exhausted",
            FailureCategory.QUOTA,
            r"\binsufficient_quota\b|\bcredit\s+balance\s+is\s+too\s+low\b",
            r"\bmonthly\s+spending\s+cap\b|\bquota\s+exceeded\b",
            reason="OpenCode 上游模型提供商配额或余额已耗尽",
        ),
        failure_rule(
            "opencode_crash",
            FailureCategory.CRASH,
            r"\bpanic:\s*runtime\s+error\b|\bfatal\s+error:\s*runtime:",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="OpenCode CLI 进程发生致命崩溃",
        ),
        failure_rule(
            "opencode_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\brate_limit_exceeded\b|\btoo\s+many\s+requests\b",
            reason="OpenCode 上游模型触发速率限制（429）",
        ),
        failure_rule(
            "opencode_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bconnection\s+refused\b|\beconnreset\b|\bunexpected\s+eof\b",
            reason="OpenCode 上游模型或本地服务网络连接瞬态波动",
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
        argv = [exe_path, "run", "--format", "json"]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _OPENCODE_VALID_VARIANTS:
            argv.extend(["--variant", ef_clean])

        # OpenCode `run` 支持经 stdin 读取多行 prompt（无位置参数时自动读 stdin）
        if "\n" not in prompt and "\r" not in prompt and len(prompt) <= 4000:
            argv.append(prompt)
            return _wrap_windows_argv(argv), None
        return _wrap_windows_argv(argv), prompt

    def turn_env(
        self,
        *,
        cwd: str = "",
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        mcp_bridge_cmd: list[str] | None = None,
        mcp_bridge_env: dict[str, str] | None = None,
    ) -> dict[str, str]:
        cfg: dict[str, Any] = {}
        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            cfg["permission"] = {"edit": "deny", "bash": "deny", "webfetch": "deny"}
        elif pm in {"workspace", "auto", "full"}:
            cfg["permission"] = {"*": "allow"}
        if mcp_bridge_cmd:
            cfg["mcp"] = {
                "modot": {
                    "type": "local",
                    "command": list(mcp_bridge_cmd),
                    "environment": dict(mcp_bridge_env or {}),
                    "enabled": True,
                }
            }
        if not cfg:
            return {}
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(cfg, ensure_ascii=False)}

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        part = obj.get("part") if isinstance(obj.get("part"), dict) else {}
        events: list[dict[str, Any]] = []
        sid = obj.get("sessionID") or obj.get("session_id") or part.get("sessionID")
        if sid:
            events.append(ir_session(str(sid)))
        if etype in {"step_start", "system", "init"}:
            return events
        if etype in {"reasoning", "thinking", "thought"}:
            txt = part.get("text") or obj.get("text") or obj.get("delta") or ""
            if txt:
                events.append(ir_thought(str(txt), delta=bool(obj.get("delta"))))
            return events
        if etype == "text":
            txt = part.get("text") or obj.get("text") or obj.get("delta") or ""
            if txt:
                self._streamed_text = True
                mid = str(part.get("messageID") or part.get("id") or obj.get("messageID") or obj.get("id") or "").strip()
                is_snap = bool(part.get("snapshot") or obj.get("mode") == "snapshot")
                comp_val = bool(part.get("completed")) if "completed" in part else (False if mid else None)
                events.append(ir_message(
                    str(txt),
                    delta=(not is_snap),
                    message_id=mid,
                    mode=("snapshot" if is_snap else "delta"),
                    completed=comp_val,
                    stage="text",
                    seq=part.get("seq") if part.get("seq") is not None else obj.get("seq"),
                ))
            return events
        if etype in {"tool_use", "tool"}:
            state_obj = part.get("state") if isinstance(part.get("state"), dict) else {}
            tname = str(part.get("tool") or obj.get("tool") or obj.get("name") or "tool")
            inp = state_obj.get("input") or part.get("input") or obj.get("input")
            inp_dict = inp if isinstance(inp, dict) else None
            st = str(state_obj.get("status") or "").lower()
            done = st in {"completed", "error", "done"}
            detail_val = state_obj.get("output") if done else inp
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="OpenCode · "),
                kind=_classify_tool_kind(tname),
                state="completed" if done else "running",
                detail=json.dumps(detail_val or "", ensure_ascii=False)[:2000] if isinstance(detail_val, (dict, list)) else str(detail_val or "")[:2000],
                step_id=str(part.get("callID") or part.get("id") or obj.get("id") or ""),
                ok=(st != "error" and not bool(state_obj.get("error"))),
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype in {"step_finish", "result"}:
            tokens = part.get("tokens") if isinstance(part.get("tokens"), dict) else (obj.get("tokens") if isinstance(obj.get("tokens"), dict) else None)
            if tokens:
                cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
                events.append(ir_usage(
                    input_tokens=int(tokens.get("input") or 0),
                    output_tokens=int(tokens.get("output") or 0),
                    cached_tokens=int(cache.get("read") or 0),
                    reasoning_tokens=int(tokens.get("reasoning") or 0),
                    is_step_snapshot=(etype == "step_finish"),
                    is_cumulative=(etype == "result"),
                ))
            return events
        if etype == "error":
            err_obj = obj.get("error")
            msg = err_obj.get("message") if isinstance(err_obj, dict) else (err_obj or obj.get("message"))
            events.append(ir_attention(str(msg or "OpenCode CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"OpenCode · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "auth", "logout"]
        return [exe_path, "auth", "login"]

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"id": "", "label": "跟随 OpenCode 默认模型"}]
        if not exe_path:
            return out
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, raw, _ = run_cmd(_wrap_windows_argv([exe_path, "models"]), exe_path=exe_path, timeout=10.0)
        if rc != 0 or not raw.strip():
            return out
        seen: set[str] = {""}
        for ln in raw.splitlines():
            s = ln.strip()
            if not s or s.startswith(("#", "-", "=")) or " " in s.split("\t")[0]:
                continue
            mid = s.split()[0].strip()
            if "/" in mid and mid not in seen and len(mid) <= 100:
                seen.add(mid)
                out.append({"id": mid, "label": mid})
                if len(out) >= 60:
                    break
        return out
