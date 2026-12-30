#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Moonshot AI Kimi Code CLI 薄适配器（`kimi --print --output-format stream-json --thinking/--no-thinking`）。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import uuid
from typing import Any, Callable

from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _classify_tool_kind, _human_tool_title,
    _wrap_windows_argv, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)

_KIMI_EFFORT_LEVELS = frozenset({"low", "medium", "high", "max"})


class KimiAdapter(CliEngineAdapter):
    """月之暗面官方 Kimi Code CLI（`kimi`；支持 stream-json、--thinking/--no-thinking、KIMI_MODEL_THINKING_EFFORT 与 --mcp-config-file）。"""

    engine_id = "kimi"
    ALIASES: tuple[str, ...] = ("kimi-code", "kimi-cli")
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
            "kimi_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+kimi(?:\s+code)?\s+(?:cli\s+)?version\b",
            r"\bno\s+such\s+option\s*:\s*(?:--output-format|--thinking|--mcp-config-file)\b",
            r"\bkimi\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Kimi Code CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "kimi_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bkimi\s+login\b",
            r"\bmoonshot_api_key\b.{0,40}(?:missing|invalid|expired|not\s+set)",
            r"\binvalid\s+authentication\b|\b401\b.{0,40}(?:unauthorized|invalid)",
            reason="Kimi Code CLI 登录态或 Moonshot API Key 已失效，请运行 kimi login",
        ),
        failure_rule(
            "kimi_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bexceeded_current_quota\b",
            r"\baccount\s+balance\s+is\s+insufficient\b|\binsufficient_quota\b",
            reason="Kimi / Moonshot 账户余额或套餐额度已耗尽",
        ),
        failure_rule(
            "kimi_crash",
            FailureCategory.CRASH,
            r"\bfatal\s+python\s+error\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Kimi Code CLI 进程发生致命崩溃",
        ),
        failure_rule(
            "kimi_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\brate_limit_reached_error\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b|\btoo\s+many\s+requests\b|\brpm\s+limit\b",
            reason="Moonshot / Kimi 上游触发速率限制（429）",
        ),
        failure_rule(
            "kimi_transient",
            FailureCategory.TRANSIENT,
            r"\bengine_overloaded_error\b",
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\beconnreset\b|\bunexpected\s+eof\b|\bservice\s+unavailable\b",
            reason="Kimi 上游引擎过载或网络连接瞬态波动",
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
        argv = [exe_path, "--print", "--output-format", "stream-json"]
        if resume_session_id:
            argv.extend(["--session", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])

        ef_clean = (effort or "").strip().lower()
        if ef_clean == "off":
            argv.append("--no-thinking")
        elif ef_clean in _KIMI_EFFORT_LEVELS:
            argv.append("--thinking")

        pm = str(permission_mode or "workspace").lower()
        if pm in {"workspace", "auto", "full"}:
            argv.append("--yolo")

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
            tf = Path(tempfile.gettempdir()) / f"modot-kimi-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            if temp_files is not None:
                temp_files.append(tf)
            argv.extend(["--mcp-config-file", str(tf)])

        # Kimi Code CLI `--print` 可直接从 stdin 读取多行提示词，避免 Windows .cmd 截断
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
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _KIMI_EFFORT_LEVELS:
            return {"KIMI_MODEL_THINKING_EFFORT": ef_clean}
        return {}

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or obj.get("role") or "").strip().lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype in {"system", "init"}:
            return events
        if etype in {"think", "thinking", "thought", "reasoning"}:
            txt = obj.get("think") or obj.get("thinking") or obj.get("text") or obj.get("delta") or obj.get("content") or ""
            if txt:
                events.append(ir_thought(str(txt), delta=bool(obj.get("delta")) or str(obj.get("subtype") or "").lower() == "delta"))
            return events
        if etype == "assistant":
            mid = str(obj.get("message_id") or obj.get("messageId") or obj.get("id") or "").strip()
            is_snap = bool(obj.get("partial") is True or str(obj.get("mode") or "").strip().lower() == "snapshot")
            msg_mode = "snapshot" if is_snap else "final"
            msg_done = not is_snap
            content = obj.get("content")
            if isinstance(content, str) and content:
                events.append(ir_message(content, delta=False, message_id=mid, mode=msg_mode, completed=msg_done, stage="assistant", seq=obj.get("seq")))
            elif isinstance(content, list):
                # 一帧只发一次消息快照，保留首个文本块相对工具和思考的位置。
                text_parts: list[str] = []
                text_pos = 0
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt in {"think", "thinking", "reasoning"}:
                        th = blk.get("think") or blk.get("thinking") or blk.get("text") or ""
                        if th:
                            events.append(ir_thought(str(th), delta=False))
                    elif bt == "text" and blk.get("text"):
                        if not text_parts:
                            text_pos = len(events)
                        text_parts.append(str(blk["text"]))
                    elif bt in {"tool_use", "tool_call"}:
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") or blk.get("arguments")
                        inp_dict = inp if isinstance(inp, dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp_dict, prefix="Kimi · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(inp or "", ensure_ascii=False)[:1200],
                            step_id=str(blk.get("id") or ""),
                            tool=tname,
                            args=inp_dict,
                        ))
                if text_parts:
                    events.insert(text_pos, ir_message(
                        "".join(text_parts), delta=False, message_id=mid, mode=msg_mode,
                        completed=msg_done, stage="assistant", seq=obj.get("seq"),
                    ))
            tool_calls = obj.get("tool_calls")
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else tc
                    tname = str(fn.get("name") or tc.get("name") or "tool")
                    raw_args = fn.get("arguments") or tc.get("input")
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except ValueError:
                            pass
                    inp_dict = raw_args if isinstance(raw_args, dict) else None
                    events.append(ir_step(
                        _human_tool_title(tname, inp_dict, prefix="Kimi · "),
                        kind=_classify_tool_kind(tname),
                        state="running",
                        detail=json.dumps(raw_args or "", ensure_ascii=False)[:1200],
                        step_id=str(tc.get("id") or ""),
                        tool=tname,
                        args=inp_dict,
                    ))
            if events:
                return events
        if etype in {"tool", "tool_result"}:
            out_v = obj.get("content") or obj.get("output") or obj.get("result") or ""
            events.append(ir_step(
                "Kimi · 工具回执",
                kind="tool",
                state="completed",
                detail=json.dumps(out_v, ensure_ascii=False)[:4000] if isinstance(out_v, (dict, list)) else str(out_v)[:4000],
                step_id=str(obj.get("tool_call_id") or obj.get("tool_use_id") or obj.get("id") or ""),
                ok=not bool(obj.get("is_error") or obj.get("error")),
                tool="tool_result",
            ))
            return events
        if etype == "user":
            msg_obj = obj.get("message") if isinstance(obj.get("message"), dict) else None
            content = msg_obj.get("content") if msg_obj is not None else obj.get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "Kimi · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
            return events
        if etype in {"text", "message"}:
            if etype == "message":
                role_val = str(
                    obj.get("role")
                    or (obj["message"].get("role") if isinstance(obj.get("message"), dict) else "")
                    or ""
                ).strip().lower()
                if role_val == "user":
                    return events
            txt = obj.get("delta") or obj.get("text") or obj.get("content") or ""
            if txt:
                mid = str(obj.get("message_id") or obj.get("messageId") or obj.get("id") or "").strip()
                is_delta = ("delta" in obj) or (etype == "text")
                is_snap = (not is_delta) and (obj.get("partial") is True or str(obj.get("mode") or "").strip().lower() == "snapshot")
                if is_delta:
                    self._streamed_text = True
                events.append(ir_message(
                    str(txt),
                    delta=is_delta,
                    message_id=mid,
                    mode=("delta" if is_delta else ("snapshot" if is_snap else "final")),
                    completed=(False if (is_delta or is_snap) else True),
                    stage=etype,
                    seq=obj.get("seq"),
                ))
            return events
        if etype == "result":
            txt = obj.get("result") or obj.get("text") or ""
            if txt and not self._streamed_text:
                events.append(ir_message(str(txt), delta=False, mode="final", completed=True, stage="turn_result"))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                    output_tokens=int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
                    cached_tokens=int(usage.get("cached_tokens") or usage.get("cache_read_tokens") or 0),
                    model_id=str(obj.get("model") or ""),
                    is_cumulative=True,
                ))
            if obj.get("is_error") or obj.get("error"):
                events.append(ir_attention(str(obj.get("error") or "Kimi Code CLI 执行失败")))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "Kimi Code CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"Kimi · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        return 256_000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        """仅只读 ~/.kimi-code/config.toml 中的默认模型名与非敏感模型别名（绝不触碰任何 API Key / Token）。"""
        out = [dict(m) for m in _DEFAULT_MODELS["kimi"]]
        seen = {m["id"] for m in out}
        cfg_model = ""
        for base_dir in (Path.home() / ".kimi-code", Path.home() / ".kimi"):
            cfg_file = base_dir / "config.toml"
            if not cfg_file.is_file():
                continue
            try:
                for ln in cfg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    m = re.match(r'^default_model\s*=\s*["\']([^"\']+)["\']', s)
                    if m and not cfg_model:
                        cfg_model = m.group(1).strip()
                    ms = re.match(r'^\[models\.["\']?([^"\'\]]+)["\']?\]', s)
                    if ms:
                        alias = ms.group(1).strip()
                        if alias and alias not in seen:
                            seen.add(alias)
                            out.append({"id": alias, "label": alias})
            except OSError:
                pass
        if cfg_model:
            if out and out[0]["id"] == "":
                out[0]["label"] = f"跟随 Kimi Code 默认（{cfg_model}）"
            if cfg_model not in seen:
                out.insert(1, {"id": cfg_model, "label": cfg_model})
        return out
