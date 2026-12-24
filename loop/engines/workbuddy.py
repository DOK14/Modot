#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tencent WorkBuddy / CodeBuddy CLI 薄适配器。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import uuid
from typing import Any, Callable

from .common import (
    CliEngineAdapter, _DEFAULT_MODELS, _classify_tool_kind, _human_tool_title,
    _norm_dir, _run_quick_cmd, _wrap_windows_argv, ir_attention, ir_message,
    ir_session, ir_step, ir_thought, ir_usage,
)

class WorkBuddyAdapter(CliEngineAdapter):
    """Tencent WorkBuddy 官方底层 CLI（`@tencent-ai/codebuddy-code` / `codebuddy`）。"""

    engine_id = "workbuddy"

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
        # 启用 --verbose --include-partial-messages 以实时流出 thinking_delta / text_delta（光学眼可读思考过程）
        argv = [exe_path, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages"]
        if resume_session_id:
            argv.extend(["--resume", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean and m_clean.lower() not in {"default", "default-model"}:
            argv.extend(["--model", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in {"minimal", "low", "medium", "high", "xhigh", "max"}:
            argv.extend(["--effort", ef_clean])
        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--permission-mode", "plan"])
        elif pm == "ask":
            argv.extend(["--permission-mode", "default"])
        elif pm in {"workspace", "auto"}:
            # 「帮我批准」映射为官方 `--permission-mode auto`，避免无头模式直接拒绝 PowerShell/Bash 命令
            argv.extend(["--permission-mode", "auto"])
        elif pm == "full":
            argv.extend(["--permission-mode", "bypassPermissions", "-y"])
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
            tf = Path(tempfile.gettempdir()) / f"modot-wb-mcp-{uuid.uuid4().hex[:12]}.json"
            tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
            if temp_files is not None:
                temp_files.append(tf)
            # 使用官方 --strict-mcp-config，仅挂载本次 Modot MCP，避免冷启时扫描加载耗时的全局 ~/.codebuddy 插件
            argv.extend(["--mcp-config", str(tf), "--strict-mcp-config"])
            if pm != "full":
                # 仅放行 Modot 自身本地 MCP 工具（后端继续由 Modot 权限审批把关），避免无头模式下直接拒绝 MCP
                argv.extend(["--allowedTools", "mcp__modot__*"])
        for extra_d in (extra_read_dirs or ()):
            try:
                ed_path = Path(extra_d).resolve()
                if ed_path.is_dir():
                    argv.extend(["--add-dir", str(ed_path)])
            except OSError:
                pass
        # 通过 stdin 传入 prompt，彻底避免 Windows cmd.exe 包装 codebuddy.cmd 时在首个换行处截断多行提示词
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        # CodeBuddy stream-json 与 Claude Code 流式格式兼容；普通文本行在基类已作为 message 处理
        etype = str(obj.get("type") or obj.get("event") or "").lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("session_id") or obj.get("sessionId")
        if sid:
            events.append(ir_session(str(sid)))
        if etype == "system":
            # system init / status / usage_update 仅提取 session_id，不污染工具步骤列表
            return events
        if etype == "stream_event" and isinstance(obj.get("event"), dict):
            se = obj["event"]
            se_type = str(se.get("type") or "").lower()
            if se_type == "content_block_delta" and isinstance(se.get("delta"), dict):
                delta_obj = se["delta"]
                d_type = str(delta_obj.get("type") or "").lower()
                if d_type == "thinking_delta" and delta_obj.get("thinking"):
                    self._streamed_thinking = True
                    events.append(ir_thought(str(delta_obj["thinking"]), delta=True))
                elif d_type == "text_delta" and delta_obj.get("text"):
                    self._streamed_text = True
                    events.append(ir_message(str(delta_obj["text"]), delta=True))
            return events
        if etype == "assistant" and isinstance(obj.get("message"), dict):
            content = obj["message"].get("content")
            if isinstance(content, list):
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    bt = str(blk.get("type") or "").lower()
                    if bt == "thinking" and blk.get("thinking"):
                        if not self._streamed_thinking:
                            events.append(ir_thought(str(blk["thinking"])))
                    elif bt == "text" and blk.get("text"):
                        events.append(ir_message(str(blk["text"]), delta=False))
                    elif bt == "tool_use":
                        tname = str(blk.get("name") or "tool")
                        inp = blk.get("input") if isinstance(blk.get("input"), dict) else None
                        events.append(ir_step(
                            _human_tool_title(tname, inp, prefix="WorkBuddy · "),
                            kind=_classify_tool_kind(tname),
                            state="running",
                            detail=json.dumps(blk.get("input") or "", ensure_ascii=False)[:1200],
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
                            "WorkBuddy · 工具回执",
                            kind="tool",
                            state="completed",
                            detail=out_txt,
                            step_id=str(blk.get("tool_use_id") or ""),
                            ok=not bool(blk.get("is_error")),
                            tool="tool_result",
                        ))
                if events:
                    return events
        if etype in {"thinking", "thought", "reasoning"}:
            txt = obj.get("delta")
            if txt is None:
                txt = obj.get("text")
            if txt is None:
                txt = obj.get("content")
            if txt is not None and str(txt) != "":
                is_delta = ("delta" in obj) or str(obj.get("subtype") or "").lower() == "delta"
                events.append(ir_thought(str(txt), delta=is_delta))
            return events
        if etype in {"tool_use", "tool_call", "tool_result"}:
            tname = str(obj.get("name") or obj.get("tool") or etype)
            inp = obj.get("input") if isinstance(obj.get("input"), dict) else None
            events.append(ir_step(
                _human_tool_title(tname, inp, prefix="WorkBuddy · "),
                kind=_classify_tool_kind(tname),
                state="completed" if etype == "tool_result" else "running",
                detail=json.dumps(obj.get("input") or obj.get("output") or "", ensure_ascii=False)[:2000],
                step_id=str(obj.get("id") or obj.get("tool_use_id") or ""),
                ok=not bool(obj.get("error")),
                tool=tname,
                args=inp,
            ))
            return events
        if etype in {"assistant", "message", "result", "text"}:
            txt = obj.get("text") or obj.get("result") or obj.get("content") or ""
            if txt:
                events.append(ir_message(str(txt), delta=(etype == "text")))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            model_usage = obj.get("modelUsage") if isinstance(obj.get("modelUsage"), dict) else None
            mu_entry: dict[str, Any] = {}
            mu_model = ""
            if model_usage:
                for mk, mv in model_usage.items():
                    if isinstance(mv, dict):
                        mu_model = str(mk)
                        mu_entry = mv
                        break
            if usage or mu_entry:
                in_tok = int((usage or {}).get("input_tokens") or mu_entry.get("inputTokens") or 0)
                cache_create = int((usage or {}).get("cache_creation_input_tokens") or mu_entry.get("cacheCreationInputTokens") or 0)
                cache_read = int((usage or {}).get("cache_read_input_tokens") or mu_entry.get("cacheReadInputTokens") or 0)
                out_tok = int((usage or {}).get("output_tokens") or mu_entry.get("outputTokens") or 0)
                ctx_win = int(mu_entry.get("contextWindow") or mu_entry.get("context_window") or 0)
                max_out = int(mu_entry.get("maxOutputTokens") or mu_entry.get("max_output_tokens") or 0)
                events.append(ir_usage(
                    input_tokens=in_tok + cache_create,
                    output_tokens=out_tok,
                    cached_tokens=cache_read,
                    context_window=ctx_win,
                    max_output_tokens=max_out,
                    model_id=mu_model or str(obj.get("model") or ""),
                    prompt_includes_cached=False,
                ))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "WorkBuddy 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"WorkBuddy · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        mfile = Path.home() / ".codebuddy" / "models.json"
        target = str(model or "").strip().lower()
        if mfile.is_file():
            try:
                raw = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
                for row in (raw.get("models") or []) if isinstance(raw, dict) else []:
                    if not isinstance(row, dict):
                        continue
                    mid = str(row.get("id") or "").strip().lower()
                    cw = int(row.get("contextWindow") or row.get("maxContextTokens") or row.get("context_window") or 0)
                    if cw > 0 and (not target or mid == target):
                        return cw, "models_cache"
            except (OSError, ValueError, TypeError):
                pass
        return 0, "unknown"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        out = [dict(m) for m in _DEFAULT_MODELS["workbuddy"]]
        seen = {m["id"] for m in out}
        mfile = Path.home() / ".codebuddy" / "models.json"
        if mfile.is_file():
            try:
                raw = json.loads(mfile.read_text(encoding="utf-8", errors="replace"))
                for row in (raw.get("models") or []) if isinstance(raw, dict) else []:
                    if isinstance(row, dict) and row.get("id"):
                        mid = str(row["id"]).strip()
                        if mid and mid not in seen:
                            seen.add(mid)
                            entry: dict[str, Any] = {"id": mid, "label": str(row.get("name") or mid)}
                            rs = row.get("reasoning") if isinstance(row.get("reasoning"), dict) else {}
                            supp = rs.get("supportedEfforts")
                            if isinstance(supp, list) and supp:
                                entry["efforts"] = [str(x).strip().lower() for x in supp if str(x).strip()]
                            out.append(entry)
            except (OSError, ValueError):
                pass
        if exe_path:
            rc, h_out, _ = _run_quick_cmd(_wrap_windows_argv([exe_path, "--help"]), exe_path=exe_path, timeout=8.0)
            if rc == 0 and h_out:
                m = re.search(r"Currently supported:\s*\(([^)]+)\)", h_out, re.I)
                if m:
                    for tok in m.group(1).split(","):
                        mid = tok.strip()
                        if mid and mid not in seen:
                            seen.add(mid)
                            out.append({"id": mid, "label": mid})
        return out

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        # CodeBuddy CLI (@tencent-ai/codebuddy-code) 没有独立的 `auth status` 子命令；
        # 若传 `auth status` 会被当成普通对话消息直接发往 copilot.tencent.com，既慢又白耗额度。
        # 因此不主动发网络探针，交由实际对话遇 401 时引导用户运行 `/login`。
        return None

    def query_quota(self, exe_path: str) -> dict[str, Any]:
        return {
            "available": False,
            "source": "portal_only",
            "note": "WorkBuddy / CodeBuddy CLI 未暴露公开 JSON 余量接口，余量请在腾讯云/WorkBuddy 控制台查看（触限时 Modot 会自动高亮提示）。",
        }
