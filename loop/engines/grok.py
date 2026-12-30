#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""xAI Grok Build CLI 薄适配器（含 .mcp.json 隔离清理、--resume/--add-dir 防冲突与 Super 额度查询）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
import uuid
from typing import Any, Callable

from .agy import _agy_workspace_lock, _ensure_git_info_exclude, prepare_workspace_json_overlay
from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    _DEFAULT_MODELS, _ce_attr, _classify_tool_kind,
    _format_reset_countdown, _human_tool_title, _norm_dir, _run_quick_cmd,
    _unwrap_nested_tool_call, _wrap_windows_argv, failure_rule, ir_attention,
    ir_message, ir_session, ir_step, ir_thought, ir_usage,
)

def _prepare_grok_workspace_mcp(
    cwd: str,
    mcp_bridge_cmd: list[str],
    mcp_bridge_env: dict[str, str] | None = None,
) -> Callable[[], None] | None:
    """将 Modot Local MCP 线程安全地临时注入 `<workspace>/.mcp.json`（Grok Build CLI 官方兼容格式），轮次结束原样还原并清理。"""
    if not cwd or not mcp_bridge_cmd:
        return None
    return prepare_workspace_json_overlay(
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


class GrokAdapter(CliEngineAdapter):
    """xAI 官方 Grok Build CLI（`grok -p --output-format stream-json --include-partial-messages` + `grok usage --json` + `grok whoami --format json`）。"""

    engine_id = "grok"
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="stream_json",
        supports_acp=False,
        warm_pool_kind="none",
        supports_quota_probe=True,
        supports_account_switch=True,
        prompt_delivery_style="grok",
        terminal_event_style="end_or_result",
        fast_session_count_mode="skip",
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 2, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "grok_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+grok\s+(?:cli\s+)?version\b",
            r"\bunexpected\s+argument\s+['\"`]?(?:--prompt-file|--reasoning-effort|--output-format)['\"`]?",
            r"\bgrok\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Grok Build CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "grok_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bgrok\s+login\b",
            r"\"isAuthenticated\"\s*:\s*false",
            r"\bxai_api_key\b.{0,40}(?:missing|invalid|expired|not\s+set)",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|authentication|invalid)",
            reason="Grok Build CLI 登录态或 xAI 凭据已失效，请运行 grok login",
        ),
        failure_rule(
            "grok_quota_exhausted",
            FailureCategory.QUOTA,
            r"\bmonthly\s+spending\s+cap\b",
            r"\bxai\s+credit\s+balance\b|\bsupergrok\s+weekly\s+quota\b",
            r"\binsufficient_quota\b|\bquota\s+(?:exceeded|exhausted)\b",
            reason="Grok Build 套餐额度或消费上限已耗尽",
        ),
        failure_rule(
            "grok_crash",
            FailureCategory.CRASH,
            r"\bthread\s+'[^']+'\s+panicked\s+at\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Grok Build CLI 进程发生致命崩溃",
        ),
        failure_rule(
            "grok_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\brate_limit_exceeded\b|\btoo\s+many\s+requests\b",
            reason="xAI / Grok 上游触发速率限制（429）",
        ),
        failure_rule(
            "grok_transient",
            FailureCategory.TRANSIENT,
            r"(?:^|\b)(?:http[/\s]*)?50[234]\b",
            r"\bupstream\s+connect\s+error\b|\bservice\s+unavailable\b",
            r"\beconnreset\b|\bunexpected\s+eof\b",
            reason="xAI / Grok 上游服务或网络连接瞬态波动",
        ),
    )

    def __init__(self) -> None:
        self._streamed_thinking = False
        self._streamed_text_buf = ""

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
        self._streamed_text_buf = ""
        argv = [exe_path, "--output-format", "stream-json", "--include-partial-messages"]
        if len(prompt) > 6000:
            pf = Path(tempfile.gettempdir()) / f"modot-grok-prompt-{uuid.uuid4().hex[:12]}.txt"
            pf.write_text(prompt, encoding="utf-8")
            if temp_files is not None:
                temp_files.append(pf)
            argv.extend(["--prompt-file", str(pf)])
        else:
            argv.extend(["-p", prompt])

        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in {"low", "medium", "high", "xhigh"}:
            argv.extend(["--reasoning-effort", ef_clean])
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])

        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--permission-mode", "plan"])
        elif pm == "ask":
            argv.extend(["--permission-mode", "default"])
        elif pm in {"workspace", "auto"}:
            # 「帮我批准」映射为官方 `--permission-mode auto`
            argv.extend(["--permission-mode", "auto"])
        elif pm == "full":
            argv.extend(["--permission-mode", "bypassPermissions", "--always-approve"])

        if mcp_bridge_cmd and cwd:
            hook = _prepare_grok_workspace_mcp(cwd, mcp_bridge_cmd, mcp_bridge_env)
            if hook is not None and cleanup_hooks is not None:
                cleanup_hooks.append(hook)
            if pm != "full":
                argv.extend(["--allow", "mcp__modot__*"])

        # Grok CLI (clap) 明确禁止 `--add-dir` 与 `--resume` / `--fork` / `--continue` 同时使用；
        # 仅在新建 Grok 会话时附带 `--add-dir`，恢复会话时附加目录已在 Prompt 路径说明中提供。
        has_session_reuse = bool(resume_session_id) or any(
            flag in argv for flag in ("--resume", "--fork", "--continue")
        )
        if not has_session_reuse:
            for extra_d in (extra_read_dirs or ()):
                try:
                    ed_path = Path(extra_d).resolve()
                    if ed_path.is_dir():
                        argv.extend(["--add-dir", str(ed_path)])
                except OSError:
                    pass

        return _wrap_windows_argv(argv), None

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "").strip().lower()
        subtype = str(obj.get("subtype") or "").strip().lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId") or obj.get("conversation_id")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "system":
            return events
        if etype in {"thought", "thinking", "reasoning", "plan"}:
            if subtype == "completed":
                return events
            txt = obj.get("delta")
            if txt is None:
                txt = obj.get("text")
            if txt is None:
                txt = obj.get("content")
            if txt is not None and str(txt) != "":
                is_delta = (subtype == "delta") or ("delta" in obj) or ("timestamp_ms" in obj)
                if is_delta:
                    self._streamed_thinking = True
                events.append(ir_thought(str(txt), delta=is_delta))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            is_partial = "timestamp_ms" in obj
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking"):
                        th_raw = str(blk["thinking"])
                        if is_partial:
                            self._streamed_thinking = True
                            events.append(ir_thought(th_raw, delta=True))
                        elif not self._streamed_thinking:
                            events.append(ir_thought(th_raw, delta=False))
                    elif bt == "text" and blk.get("text"):
                        txt_raw = str(blk["text"])
                        if is_partial:
                            # Grok CLI 在每个流式片段结束后会再吐一条带 timestamp_ms 的整句汇总；
                            # 若与刚流出的累积文本完全一致，降级为非增量终稿避免前端重复拼接两遍。
                            if self._streamed_text_buf and txt_raw == self._streamed_text_buf:
                                events.append(ir_message(txt_raw, delta=False))
                                self._streamed_text_buf = ""
                            else:
                                self._streamed_text_buf += txt_raw
                                events.append(ir_message(txt_raw, delta=True))
                        else:
                            self._streamed_text_buf = ""
                            events.append(ir_message(txt_raw, delta=False))
                    elif bt == "tool_use":
                        self._streamed_thinking = False
                        self._streamed_text_buf = ""
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="Grok · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(blk.get("input") or "", ensure_ascii=False)[:1500],
                            step_id=str(blk.get("id") or ""),
                            tool=tname,
                            args=inp,
                        ))
            return events
        if etype == "user" and isinstance(obj.get("message"), dict):
            self._streamed_thinking = False
            self._streamed_text_buf = ""
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if isinstance(blk, dict) and str(blk.get("type") or "").lower() == "tool_result":
                        out_c = blk.get("content")
                        out_txt = json.dumps(out_c, ensure_ascii=False)[:4000] if isinstance(out_c, (dict, list)) else str(out_c or "")[:4000]
                        events.append(ir_step(
                            "Grok · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
            return events
        if etype in {"text", "text_delta", "message", "delta"}:
            txt = obj.get("delta") or obj.get("text") or obj.get("content") or ""
            if txt:
                events.append(ir_message(str(txt), delta=etype in {"text", "text_delta", "delta"}))
            return events
        if etype in {"tool_call", "tool_call_update", "tool_use", "tool_result"}:
            self._streamed_thinking = False
            self._streamed_text_buf = ""
            parsed_tc = _unwrap_nested_tool_call(obj, etype=etype, subtype=subtype, max_detail_chars=3000)
            tname = parsed_tc["tool"]
            inp_dict = parsed_tc["args"]
            events.append(ir_step(
                _human_tool_title(tname, inp_dict, prefix="Grok · "),
                kind=_classify_tool_kind(tname),
                state=parsed_tc["state"],
                detail=parsed_tc["detail"],
                step_id=parsed_tc["step_id"],
                ok=parsed_tc["ok"],
                tool=tname,
                args=inp_dict,
            ))
            return events
        if etype == "usage":
            events.append(ir_usage(
                input_tokens=int(obj.get("inputTokens") or obj.get("input_tokens") or obj.get("prompt_tokens") or 0),
                output_tokens=int(obj.get("outputTokens") or obj.get("output_tokens") or obj.get("completion_tokens") or 0),
                cached_tokens=int(obj.get("cacheReadTokens") or obj.get("cachedTokens") or obj.get("cached_tokens") or obj.get("cache_read_tokens") or 0),
                reasoning_tokens=int(obj.get("reasoningTokens") or obj.get("reasoning_tokens") or 0),
                context_window=int(obj.get("contextWindow") or obj.get("context_window") or 0),
                model_id=str(obj.get("model") or ""),
            ))
            return events
        if etype in {"end", "result"}:
            txt = obj.get("result") or obj.get("text") or obj.get("response") or ""
            if txt:
                events.append(ir_message(str(txt), delta=False))
            if obj.get("error") or obj.get("is_error"):
                events.append(ir_attention(str(obj.get("error") or obj.get("result") or "Grok Build CLI 执行失败"), level="error"))
            u = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if u:
                events.append(ir_usage(
                    input_tokens=int(u.get("inputTokens") or u.get("input_tokens") or u.get("prompt_tokens") or 0),
                    output_tokens=int(u.get("outputTokens") or u.get("output_tokens") or u.get("completion_tokens") or 0),
                    cached_tokens=int(u.get("cacheReadTokens") or u.get("cachedTokens") or u.get("cached_tokens") or 0),
                    reasoning_tokens=int(u.get("reasoningTokens") or u.get("reasoning_tokens") or 0),
                    context_window=int(u.get("contextWindow") or u.get("context_window") or 0),
                    model_id=str(u.get("model") or obj.get("model") or ""),
                ))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("message") or obj.get("error") or "Grok Build CLI 出错"), level="error"))
            return events
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "whoami", "--format", "json"]), exe_path=exe_path, timeout=14.0)
        raw = (out or err or "").strip()
        if raw:
            b0, b1 = raw.find("{"), raw.rfind("}")
            if b0 >= 0 and b1 > b0:
                try:
                    parsed = json.loads(raw[b0 : b1 + 1])
                    if isinstance(parsed, dict) and isinstance(parsed.get("isAuthenticated"), bool):
                        authed = bool(parsed["isAuthenticated"])
                        uinfo = parsed.get("userInfo") if isinstance(parsed.get("userInfo"), dict) else {}
                        email = str(uinfo.get("email") or "").strip()
                        detail = f"Signed in as {email}" if (authed and email) else ("已登录" if authed else "尚未登录，请运行 grok login")
                        return {"authenticated": authed, "source": "grok_whoami_json", "detail": detail[:160]}
                except ValueError:
                    pass
        if rc == 0 and "logged in" in raw.lower():
            return {"authenticated": True, "source": "grok_whoami", "detail": raw.splitlines()[0][:160]}
        if "not logged in" in raw.lower() or "unauthenticated" in raw.lower():
            return {"authenticated": False, "source": "grok_whoami", "detail": "尚未登录，请运行 grok login"}
        return None

    def query_quota(self, exe_path: str) -> dict[str, Any] | None:
        """通过官方 `grok usage --json` 读取当前订阅套餐用量与重置倒计时（绝不读凭据）。"""
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "usage", "--json"]), exe_path=exe_path, timeout=30.0)
        raw = (out or "").strip()
        b0, b1 = raw.find("{"), raw.rfind("}")
        if rc != 0 or b0 < 0 or b1 <= b0:
            return {
                "available": False,
                "source": "grok_usage_json",
                "note": (err or out or "暂未获取到 Grok 套餐余量，请稍后点重新自检。").strip()[:220],
            }
        try:
            data = json.loads(raw[b0 : b1 + 1])
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("status") not in {"ok", None}:
            return None
        plan = str(data.get("plan") or "Grok").strip()
        period = str(data.get("period") or "weekly").strip().lower()
        used_raw = data.get("usedPercent")
        rem_pct = round(max(0.0, min(100.0, 100.0 - float(used_raw))), 1) if isinstance(used_raw, (int, float)) else None
        reset_iso, reset_in = _format_reset_countdown(data.get("resetsAt"))
        payg = data.get("payAsYouGo") if isinstance(data.get("payAsYouGo"), dict) else {}
        payg_mode = str(payg.get("mode") or "").strip()
        payg_note = f"按量模式：{payg_mode}" if payg_mode else ""
        win_key = "weekly" if "week" in period else ("5h" if "5" in period or "hour" in period else period)
        lbl = f"周额度（{plan}）" if win_key == "weekly" else f"{period} 额度（{plan}）"
        return {
            "available": True,
            "source": "grok_usage_json",
            "description": f"{plan} 套餐" + (f" · {payg_note}" if payg_note else ""),
            "fetchedAt": time.time(),
            "groups": [
                {
                    "name": f"Grok Build ({plan})",
                    "description": payg_note,
                    "buckets": [
                        {
                            "id": f"grok-{win_key}",
                            "window": win_key,
                            "label": lbl,
                            "remainingPercent": rem_pct,
                            "resetAt": reset_iso,
                            "resetIn": reset_in,
                        }
                    ],
                }
            ],
        }

    def list_models(self, exe_path: str) -> list[dict[str, str]]:
        fallback = list(_DEFAULT_MODELS["grok"])
        if not exe_path:
            return fallback
        # 首次启动 Grok 后台服务约需 10-16 秒，给足 28 秒避免误超时回落到旧占位列表
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, _ = run_cmd(_wrap_windows_argv([exe_path, "models"]), exe_path=exe_path, timeout=28.0)
        if rc != 0 or not out.strip():
            return fallback
        found: list[dict[str, str]] = [{"id": "", "label": "跟随 Grok Build 默认模型"}]
        seen: set[str] = {""}
        in_list = "available models:" not in out.lower()
        for ln in out.splitlines():
            s = ln.strip()
            if s.lower().startswith("available models:"):
                in_list = True
                continue
            if not in_list or not s:
                continue
            m = re.match(r"^[-*•]\s+([A-Za-z0-9][A-Za-z0-9._:/-]{1,64})(.*)$", s)
            if not m:
                continue
            mid = m.group(1).strip()
            tail = m.group(2).strip()
            if mid.lower() in {"default", "model", "models", "available", "name", "id"} or mid in seen:
                continue
            seen.add(mid)
            label = f"{mid} (默认)" if "(default)" in tail.lower() else mid
            found.append({"id": mid, "label": label})
        return found if len(found) > 1 else fallback

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        if not exe_path:
            return []
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, _ = run_cmd(
            _wrap_windows_argv([exe_path, "sessions", "list", "--all", "-n", str(max(1, min(100, int(limit))))]),
            exe_path=exe_path,
            timeout=10.0,
        )
        if rc != 0 or not out.strip() or "no sessions found" in out.lower():
            return []
        rows: list[dict[str, Any]] = []
        for ln in out.splitlines():
            s = ln.strip()
            if not s or s.lower().startswith(("id ", "session", "---", "no sessions")):
                continue
            parts = re.split(r"\s{2,}|\t|\|", s)
            if len(parts) >= 1 and len(parts[0].strip()) >= 6:
                sid_v = parts[0].strip()
                title_v = parts[1].strip() if len(parts) >= 2 else sid_v
                rows.append({
                    "id": sid_v,
                    "engine": "grok",
                    "title": title_v[:100],
                    "cwd": cwd or "",
                    "updatedAt": parts[2].strip() if len(parts) >= 3 else "",
                    "source": "grok_sessions_list",
                })
                if len(rows) >= limit:
                    break
        return rows
