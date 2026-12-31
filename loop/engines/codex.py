#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""OpenAI Codex CLI 薄适配器（exec JSON 流 + rollout 本机会话读取 + 额度解析）。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from typing import Any, Callable

from .common import (
    CRASH_EXIT_CODES, CliEngineAdapter, EngineCapabilities, FailureCategory, FailureRule,
    IS_WINDOWS, _CREATE_NO_WINDOW, _DEFAULT_MODELS, _ce_attr,
    _classify_tool_kind, _format_reset_countdown, _human_tool_title, _norm_dir,
    _run_quick_cmd, _short_shell_label, _toml_str, _wrap_windows_argv,
    ensure_subprocess_env, failure_rule, ir_attention, ir_message, ir_session,
    ir_step, ir_thought, ir_usage,
)


def _codex_home() -> Path:
    explicit = os.environ.get("CODEX_HOME", "").strip()
    return Path(explicit).expanduser() if explicit else (Path.home() / ".codex")


def _clean_win_path(path_str: Any) -> str:
    s = str(path_str or "").strip()
    if s.startswith("\\\\?\\UNC\\"):
        return "\\\\" + s[8:]
    if s.startswith("\\\\?\\"):
        return s[4:]
    return s


_CODEX_BOILERPLATE_PREFIXES = (
    "# AGENTS.md instructions",
    "<INSTRUCTIONS>",
    "<environment_context>",
    "<permissions instructions>",
    "<collaboration_mode>",
    "<turn_aborted>",
    "<user_instructions>",
)

_RE_UUID_ONLY = re.compile(
    r"^(?:rollout-[\dT-]+-)?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.I,
)


def _strip_modot_preamble(text: str) -> str:
    s = str(text or "").strip()
    if s.startswith("[Modot 宿主协作环境说明]"):
        parts = re.split(r"\r?\n\s*\r?\n", s, maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""
    return s


def _is_codex_boilerplate(text: str) -> bool:
    s = str(text or "").strip()
    if not s:
        return True
    return any(s.startswith(prefix) for prefix in _CODEX_BOILERPLATE_PREFIXES)


def _read_tail_lines(path: Path, *, max_bytes: int = 2 * 1024 * 1024, max_lines: int = 200) -> list[str]:
    """O(1) 有界读取大文件尾部若干行（最多读 max_bytes 字节），杜绝数 GB 外部 rollout 日志撑爆内存。"""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    start = max(0, size - max(4096, int(max_bytes)))
    try:
        with path.open("rb") as fp:
            if start > 0:
                fp.seek(start)
            chunk = fp.read(min(size - start, max(4096, int(max_bytes))))
    except OSError:
        return []
    text = chunk.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines[-max_lines:] if max_lines > 0 else lines


def _extract_codex_rollout_title(rf_path: Path) -> str:
    try:
        with rf_path.open("rb") as fp:
            head = fp.read(256 * 1024).decode("utf-8", errors="replace")
        for idx, raw in enumerate(head.splitlines()):
            if idx > 80:
                break
            if not raw.strip() or len(raw) > 256_000:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
            if payload.get("role") != "user":
                continue
            content = payload.get("content")
            if isinstance(content, str):
                txt = content
            elif isinstance(content, list):
                txt = "\n".join(str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("text"))
            else:
                txt = ""
            cleaned = _strip_modot_preamble(txt)
            if not cleaned or _is_codex_boilerplate(cleaned):
                continue
            first_line = next((ln.strip() for ln in cleaned.splitlines() if ln.strip()), "")
            if first_line:
                return first_line[:90]
    except OSError:
        pass
    return ""


_CODEX_VALID_EFFORTS = frozenset({
    "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
})


class CodexAdapter(CliEngineAdapter):
    """OpenAI Codex CLI（`codex exec --json` / `codex exec resume` + `-c mcp_servers.modot...`）。"""

    engine_id = "codex"
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="codex_exec",
        supports_acp=False,
        acp_fallback_to_legacy=True,
        warm_pool_kind="codex",
        warm_pool_env_prefix="MODOT_CODEX_WARM",
        warm_pool_loader="loop.codex_app_server_pool:POOL",
        warm_pool_mcp_fingerprint=True,
        supports_quota_probe=True,
        supports_account_switch=True,
        prompt_delivery_style="codex",
        terminal_event_style="turn_lifecycle",
        default_reasoning_models=("gpt-5.4", "gpt-5.3-codex", "gpt-5-codex", "o3"),
        supports_permission_mode_sync=True,
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule(
            "codex_version_unsupported",
            FailureCategory.VERSION_UNSUPPORTED,
            r"\bunsupported\s+codex\s+(?:cli\s+)?version\b",
            r"\bunrecognized\s+(?:option|argument)\s+['\"`]?(?:--skip-git-repo-check|--json|exec)['\"`]?",
            r"\bcodex\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)",
            reason="Codex CLI 版本过低，请升级到最新官方版本",
        ),
        failure_rule(
            "codex_auth_expired",
            FailureCategory.AUTH_EXPIRED,
            r"\bcodex\s+login\b",
            r"\brefresh_token_reused\b",
            r"\btoken_expired\b",
            r"\bopenai_api_key\b.{0,40}(?:missing|invalid|expired|not\s+set)",
            r"\binvalid_api_key\b",
            r"(?:^|\b)401\b.{0,40}(?:unauthorized|invalid|authentication)",
            reason="Codex CLI 登录态或 API 凭据已失效，请重新运行 codex login",
        ),
        failure_rule(
            "codex_quota_exhausted",
            FailureCategory.QUOTA,
            r"\binsufficient_quota\b",
            r"\busage_limit_reached\b",
            r"you(?:'ve| have)\s+hit\s+your\s+usage\s+limit",
            r"\bchatgpt\s+(?:plus|pro|team)\s+usage\s+limit\b",
            r"\bexceeded\s+your\s+current\s+quota\b",
            reason="Codex 账户配额或套餐额度已用尽",
        ),
        failure_rule(
            "codex_crash",
            FailureCategory.CRASH,
            r"\bthread\s+'[^']+'\s+panicked\s+at\b",
            r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b",
            exit_codes=CRASH_EXIT_CODES,
            reason="Codex CLI 进程异常崩溃",
        ),
        failure_rule(
            "codex_rate_limit",
            FailureCategory.RATE_LIMIT,
            r"\brate_limit_exceeded\b",
            r"(?:^|\b)(?:http[/\s]*)?429\b",
            r"\btoo\s+many\s+requests\b",
            reason="OpenAI / Codex 上游触发速率限制（429）",
        ),
        failure_rule(
            "codex_transient",
            FailureCategory.TRANSIENT,
            r"\bstream\s+disconnected\s+before\s+completion\b",
            r"\b(?:http[/\s]*)?50[234]\b",
            r"\beconnreset\b|\bunexpected\s+eof\b|\bservice\s+unavailable\b",
            reason="Codex 上游流连接或服务端瞬态波动",
        ),
    )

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
        sandbox_map = {
            "readonly": "read-only",
            # 单次 `codex exec` 无双向审批协议；ask 档降级单次执行时严格保持 read-only，严禁静默改文件/跑命令。
            # 交互审批由 Codex app-server 暖池（approvalPolicy="untrusted"）桥接到 Modot 审批卡完成。
            "ask": "read-only",
            "workspace": "workspace-write",
            "auto": "workspace-write",
            "full": "danger-full-access",
        }
        pm = str(permission_mode or "workspace").lower()
        sb = sandbox_map.get(pm, "workspace-write")
        m_clean = (model or "").strip()
        if m_clean.lower() == "default":
            m_clean = ""

        if resume_session_id:
            # 官方 `codex exec resume [OPTIONS] [SESSION_ID] [PROMPT]` 不支持 `-s`，所有选项必须在 SESSION_ID 之前
            argv = [exe_path, "exec", "resume", "--json", "--skip-git-repo-check"]
            if pm == "full":
                argv.append("--dangerously-bypass-approvals-and-sandbox")
            else:
                argv.extend(["-c", f"sandbox_mode={_toml_str(sb)}"])
        else:
            argv = [exe_path, "exec", "--json", "--skip-git-repo-check", "-s", sb]

        if m_clean:
            argv.extend(["-m", m_clean])
        ef_clean = (effort or "").strip().lower()
        if ef_clean in _CODEX_VALID_EFFORTS:
            argv.extend(["-c", f"model_reasoning_effort={_toml_str(ef_clean)}"])

        # 单次运行内联注入 Modot Local MCP（不改用户 ~/.codex/config.toml）
        # 仅放行 Modot 自身本地 MCP 通道（Modot 后端继续走 permissions.authorize() 审批卡），避免 codex exec 无头模式直接拒调 MCP
        if mcp_bridge_cmd:
            argv.extend(["-c", f"mcp_servers.modot.command={_toml_str(mcp_bridge_cmd[0])}"])
            args_toml = "[" + ", ".join(_toml_str(a) for a in mcp_bridge_cmd[1:]) + "]"
            argv.extend(["-c", f"mcp_servers.modot.args={args_toml}"])
            argv.extend(["-c", 'mcp_servers.modot.default_tools_approval_mode="approve"'])
            if mcp_bridge_env:
                for ek, ev in mcp_bridge_env.items():
                    argv.extend(["-c", f"mcp_servers.modot.env.{ek}={_toml_str(ev)}"])

        if resume_session_id:
            argv.append(resume_session_id)
        argv.append("-")
        return _wrap_windows_argv(argv), prompt

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("type") or obj.get("event") or "")
        events: list[dict[str, Any]] = []
        if etype == "thread.started":
            tid = obj.get("thread_id") or obj.get("session_id")
            if tid:
                events.append(ir_session(str(tid)))
            return events
        if etype == "turn.started":
            return events
        if etype == "item.delta":
            itype_d = str(obj.get("item_type") or "").strip().lower()
            delta_txt = str(obj.get("delta") or "")
            item_id_d = str(obj.get("item_id") or obj.get("itemId") or "").strip()
            seq_d = obj.get("seq") if obj.get("seq") is not None else obj.get("sequence")
            if delta_txt:
                if itype_d == "agent_message":
                    events.append(ir_message(
                        delta_txt,
                        delta=True,
                        message_id=item_id_d,
                        mode="delta",
                        completed=False,
                        stage="item_delta",
                        seq=seq_d,
                    ))
                elif itype_d == "reasoning":
                    events.append(ir_thought(delta_txt, delta=True))
            return events
        if etype == "usage.updated":
            ctx_win = int(obj.get("model_context_window") or 0)
            events.append(ir_usage(
                input_tokens=obj.get("input_tokens") or 0,
                output_tokens=obj.get("output_tokens") or 0,
                cached_tokens=obj.get("cached_input_tokens") or 0,
                reasoning_tokens=obj.get("reasoning_tokens") or 0,
                context_window=ctx_win,
                prompt_includes_cached=True,
                is_step_snapshot=True,
            ))
            return events
        if etype in {"item.started", "item.updated", "item.completed"}:
            item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            item_id = str(item.get("id") or "")
            done = etype == "item.completed"
            if itype == "error":
                msg = str(item.get("message") or "")
                # 忽略 Codex 切换/缺元数据时的纯提示性 item error，避免污染步骤列表
                if any(k in msg for k in ("Model metadata for", "was recorded with model")):
                    return events
                if msg:
                    events.append(ir_attention(msg, level="warning"))
                return events
            if itype == "reasoning":
                txt = item.get("text") or item.get("summary") or ""
                if isinstance(txt, list):
                    parts_r = []
                    for x in txt:
                        if isinstance(x, dict):
                            t_piece = x.get("text") or x.get("summary") or ""
                            if t_piece:
                                parts_r.append(str(t_piece))
                        elif x:
                            parts_r.append(str(x))
                    txt = "\n\n".join(parts_r)
                if txt:
                    events.append(ir_thought(str(txt)))
                return events
            if itype == "agent_message":
                txt = item.get("text") or ""
                seq_m = obj.get("seq") if obj.get("seq") is not None else item.get("seq")
                if done:
                    if txt or item_id:
                        events.append(ir_message(
                            str(txt),
                            delta=False,
                            message_id=item_id,
                            mode="final",
                            completed=True,
                            stage="item_completed",
                            seq=seq_m,
                        ))
                elif txt:
                    events.append(ir_message(
                        str(txt),
                        delta=False,
                        message_id=item_id,
                        mode="snapshot",
                        completed=False,
                        stage=etype.replace(".", "_"),
                        seq=seq_m,
                    ))
                return events
            if itype == "command_execution":
                cmd = str(item.get("command") or "")
                exit_code = item.get("exit_code")
                out = str(item.get("aggregated_output") or "")
                ok = (exit_code in (None, 0)) if done else True
                short_cmd = _short_shell_label(cmd)
                step_args: dict[str, Any] = {"command": cmd} if cmd else {}
                if exit_code is not None:
                    step_args["exit_code"] = exit_code
                events.append(ir_step(
                    f"运行命令：{short_cmd}" if short_cmd else "运行终端命令",
                    kind="run",
                    state="completed" if done else "running",
                    detail=out or (f"exit={exit_code}" if exit_code is not None else ""),
                    step_id=item_id,
                    ok=ok,
                    tool="run_command",
                    args=step_args,
                ))
                return events
            if itype == "file_change":
                changes = item.get("changes") or []
                paths = [str(c.get("path") or "") for c in changes if isinstance(c, dict) and c.get("path")]
                short_names = [Path(p).name for p in paths[:3]]
                events.append(ir_step(
                    f"修改文件：{', '.join(short_names)}" if short_names else "修改项目文件",
                    kind="edit",
                    state="completed" if done else "running",
                    detail="\n".join(paths[:30]),
                    step_id=item_id,
                    ok=item.get("status") != "failed",
                    tool="edit_file",
                    args={"files": paths[:30]} if paths else None,
                ))
                return events
            if itype in {"mcp_tool_call", "web_search", "tool_call"}:
                tname = str(item.get("tool") or item.get("name") or itype)
                server = str(item.get("server") or "")
                label = f"{server}.{tname}" if server else tname
                raw_args = item.get("arguments")
                if isinstance(raw_args, dict):
                    step_args = raw_args
                elif item.get("query"):
                    step_args = {"query": str(item.get("query"))}
                elif raw_args:
                    step_args = {"arguments": str(raw_args)[:600]}
                else:
                    step_args = {}
                raw_res = item.get("result") or item.get("error") or item.get("output") or ""
                detail_txt = json.dumps(raw_res, ensure_ascii=False)[:4000] if isinstance(raw_res, (dict, list)) else str(raw_res)[:4000]
                events.append(ir_step(
                    _human_tool_title(label, step_args, prefix="调用工具："),
                    kind=_classify_tool_kind(tname),
                    state="completed" if done else "running",
                    detail=detail_txt,
                    step_id=item_id,
                    ok=not bool(item.get("error")),
                    tool=label,
                    args=step_args or None,
                ))
                return events
            if itype == "context_compaction":
                events.append(ir_step(
                    "Codex · 上下文自动压缩",
                    kind="context",
                    state="completed" if done else "running",
                    detail="Codex 会话上下文已自动压缩",
                    step_id=item_id,
                    tool="context_compaction",
                ))
                return events
            if itype:
                events.append(ir_step(
                    f"Codex · {itype}",
                    kind=_classify_tool_kind(itype),
                    state="completed" if done else "running",
                    detail=json.dumps(item, ensure_ascii=False)[:1200],
                    step_id=item_id,
                    tool=itype,
                ))
                return events
        if etype == "turn.completed":
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            ctx_win = int(obj.get("model_context_window") or usage.get("model_context_window") or 0)
            if usage:
                events.append(ir_usage(
                    input_tokens=usage.get("input_tokens") or 0,
                    output_tokens=usage.get("output_tokens") or 0,
                    cached_tokens=usage.get("cached_input_tokens") or 0,
                    reasoning_tokens=usage.get("reasoning_tokens") or 0,
                    context_window=ctx_win,
                    prompt_includes_cached=True,
                ))
            return events
        if etype in {"turn.failed", "error"}:
            err = obj.get("error")
            msg = err.get("message") if isinstance(err, dict) else (obj.get("message") or str(err or "Codex 执行出错"))
            events.append(ir_attention(str(msg), level="error"))
            return events
        return [ir_step(f"Codex · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500])]

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "login", "status"]), exe_path=exe_path, timeout=6.0)
        detail = (out or err or "").strip()[:200]
        if rc == 0:
            return {"authenticated": True, "source": "codex_login_status", "detail": detail or "已登录"}
        if rc in (1, 2):
            return {"authenticated": False, "source": "codex_login_status", "detail": detail or "尚未登录"}
        return None

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        """从 ~/.codex/models_cache.json 读取对应模型的真实 context_window（绝不触碰凭据）。"""
        codex_home = _codex_home()
        target = str(model or "").strip().lower()
        if not target:
            cfg_file = codex_home / "config.toml"
            if cfg_file.is_file():
                try:
                    for ln in cfg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        s = ln.strip()
                        if s.startswith("["):
                            break
                        m = re.match(r'^model\s*=\s*["\']([^"\']+)["\']', s)
                        if m:
                            target = m.group(1).strip().lower()
                            break
                except OSError:
                    pass
        cache_file = codex_home / "models_cache.json"
        if cache_file.is_file():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
                rows = (data.get("models") or []) if isinstance(data, dict) else []
                fallback_win = 0
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    cw = int(row.get("context_window") or 0)
                    if cw <= 0:
                        continue
                    slug = str(row.get("slug") or row.get("id") or "").strip().lower()
                    if target and slug == target:
                        return cw, "models_cache"
                    if not fallback_win and str(row.get("visibility") or "").lower() != "hide":
                        fallback_win = cw
                if fallback_win > 0:
                    return fallback_win, "models_cache"
            except (OSError, ValueError, TypeError):
                pass
        return 272000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, Any]]:
        """仅只读 ~/.codex/config.toml 的默认模型/强度与 ~/.codex/models_cache.json 模型与推理档位列表（绝不触碰任何凭据文件）。"""
        codex_home = _codex_home()
        cfg_model = ""
        cfg_effort = ""
        cfg_file = codex_home / "config.toml"
        if cfg_file.is_file():
            try:
                for ln in cfg_file.read_text(encoding="utf-8", errors="replace").splitlines():
                    s = ln.strip()
                    if s.startswith("["):
                        break
                    m = re.match(r'^model\s*=\s*["\']([^"\']+)["\']', s)
                    if m:
                        cfg_model = m.group(1).strip()
                        continue
                    me = re.match(r'^model_reasoning_effort\s*=\s*["\']([^"\']+)["\']', s)
                    if me:
                        cfg_effort = me.group(1).strip().lower()
            except OSError:
                pass

        visible_rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        cache_file = codex_home / "models_cache.json"
        if cache_file.is_file():
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8", errors="replace"))
                for row in (data.get("models") or []) if isinstance(data, dict) else []:
                    if not isinstance(row, dict):
                        continue
                    slug = str(row.get("slug") or row.get("id") or "").strip()
                    if not slug or slug in seen:
                        continue
                    seen.add(slug)
                    label = str(row.get("display_name") or row.get("name") or slug).strip()
                    vis = str(row.get("visibility") or "").strip().lower()
                    # 合规保守策略：仅展示官方公开可见模型（以及用户自己在 config.toml 配置的默认模型），不暴露 visibility=hide 内部模型
                    if vis == "hide" and slug != cfg_model:
                        continue
                    raw_levels = row.get("supported_reasoning_levels")
                    efforts: list[str] = []
                    effort_descs: dict[str, str] = {}
                    if isinstance(raw_levels, list):
                        for lv in raw_levels:
                            if isinstance(lv, dict):
                                ef_v = str(lv.get("effort") or "").strip().lower()
                                if ef_v and ef_v not in efforts:
                                    efforts.append(ef_v)
                                    desc_v = str(lv.get("description") or "").strip()
                                    if desc_v:
                                        effort_descs[ef_v] = desc_v
                            elif isinstance(lv, str) and lv.strip():
                                ef_v = lv.strip().lower()
                                if ef_v not in efforts:
                                    efforts.append(ef_v)
                    def_ef = str(row.get("default_reasoning_level") or "").strip().lower()
                    item: dict[str, Any] = {"id": slug, "label": label}
                    if efforts:
                        item["efforts"] = efforts
                    if def_ef:
                        item["defaultEffort"] = def_ef
                    if effort_descs:
                        item["effortDescriptions"] = effort_descs
                    visible_rows.append(item)
            except (OSError, ValueError):
                pass

        cfg_match = next((r for r in visible_rows if r["id"] == cfg_model), None) if cfg_model else None
        default_entry: dict[str, Any] = {
            "id": "",
            "label": f"跟随 Codex 默认（{cfg_model}）" if cfg_model else "跟随 Codex 默认配置",
        }
        if cfg_match and cfg_match.get("efforts"):
            default_entry["efforts"] = list(cfg_match["efforts"])
        if cfg_match and cfg_match.get("effortDescriptions"):
            default_entry["effortDescriptions"] = dict(cfg_match["effortDescriptions"])
        if cfg_effort:
            default_entry["defaultEffort"] = cfg_effort
        elif cfg_match and cfg_match.get("defaultEffort"):
            default_entry["defaultEffort"] = str(cfg_match["defaultEffort"])

        out: list[dict[str, Any]] = [default_entry]
        added: set[str] = {""}
        if cfg_model and cfg_model not in added:
            out.append(dict(cfg_match) if cfg_match else {"id": cfg_model, "label": cfg_model})
            added.add(cfg_model)
        for r in visible_rows:
            if r["id"] not in added:
                out.append(r)
                added.add(r["id"])
        if len(out) == 1:
            for r in _DEFAULT_MODELS["codex"]:
                if r["id"] not in added:
                    out.append(dict(r))
                    added.add(r["id"])
        return out

    def query_quota(self, exe_path: str) -> dict[str, Any]:
        """只读读取本机最新 Codex rollout 中的 rate_limits 快照（如为空则诚实标注以官方 /usage 为准）。"""
        sessions_root = _codex_home() / "sessions"
        if sessions_root.is_dir():
            rollouts = sorted(sessions_root.rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            for rf in rollouts[:5]:
                lines = _read_tail_lines(rf, max_bytes=2 * 1024 * 1024, max_lines=160)
                if not lines:
                    continue
                for line in reversed(lines):
                    if len(line) > 512_000 or "rate_limits" not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        continue
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
                    rl = payload.get("rate_limits") if isinstance(payload, dict) else None
                    if isinstance(rl, dict) and rl:
                        primary = rl.get("primary") if isinstance(rl.get("primary"), dict) else {}
                        secondary = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else {}
                        buckets: list[dict[str, Any]] = []
                        if isinstance(secondary.get("used_percent"), (int, float)):
                            iso_r, cd = _format_reset_countdown(secondary.get("resets_at"))
                            buckets.append({
                                "id": "codex-weekly",
                                "window": "weekly",
                                "label": "周额度",
                                "remainingPercent": max(0, min(100, round(100.0 - float(secondary["used_percent"])))),
                                "resetAt": iso_r,
                                "resetIn": cd,
                            })
                        if isinstance(primary.get("used_percent"), (int, float)):
                            iso_r, cd = _format_reset_countdown(primary.get("resets_at"))
                            buckets.append({
                                "id": "codex-5h",
                                "window": "5h",
                                "label": "5 小时额度",
                                "remainingPercent": max(0, min(100, round(100.0 - float(primary["used_percent"])))),
                                "resetAt": iso_r,
                                "resetIn": cd,
                            })
                        return {
                            "available": True,
                            "source": "local_rollout_snapshot",
                            "groups": [{"name": "Codex 订阅额度", "buckets": buckets}] if buckets else [],
                            "primaryUsedPercent": primary.get("used_percent"),
                            "primaryResetsAt": primary.get("resets_at"),
                            "secondaryUsedPercent": secondary.get("used_percent"),
                            "secondaryResetsAt": secondary.get("resets_at"),
                            "snapshotAt": rf.stat().st_mtime,
                            "note": "来自本机最近一次 Codex 会话记录快照（以官方 /usage 实时为准）。",
                        }
        return {
            "available": False,
            "source": "cli_per_turn_only",
            "note": "Codex 非交互模式每轮返回精确 Token 消耗；5 小时/周剩余百分比在当前版本未暴露实时 JSON，可在终端运行 `codex` 后输入 `/usage` 查看。",
        }

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        codex_home = _codex_home()
        if not codex_home.is_dir():
            return []
        by_id: dict[str, dict[str, Any]] = {}

        # 1. 读取 session_index.jsonl（有界读尾 2MB，防历史索引过大撑爆内存）
        idx_file = codex_home / "session_index.jsonl"
        if idx_file.is_file():
            for raw in _read_tail_lines(idx_file, max_bytes=2 * 1024 * 1024, max_lines=max(limit * 8, 400)):
                if not raw.strip() or len(raw) > 256_000:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue
                sid = str(row.get("id") or row.get("session_id") or "").strip()
                if not sid:
                    continue
                by_id[sid] = {
                    "id": sid,
                    "engine": "codex",
                    "title": _strip_modot_preamble(str(row.get("thread_name") or row.get("title") or sid))[:120] or sid,
                    "cwd": _clean_win_path(row.get("cwd") or ""),
                    "updatedAt": str(row.get("updated_at") or row.get("created_at") or ""),
                    "source": "session_index",
                }

        # 2. 只读扫描 state_5.sqlite 补齐目录/标题/时间戳（严格 ?mode=ro，绝不加锁写入）
        db_path = codex_home / "state_5.sqlite"
        if db_path.is_file():
            try:
                conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
                try:
                    cur = conn.cursor()
                    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                    if "threads" in tables:
                        cols = {r[1] for r in cur.execute("PRAGMA table_info(threads)").fetchall()}
                        sel = [c for c in ("id", "title", "cwd", "updated_at", "created_at", "rollout_path", "git_branch") if c in cols]
                        if "id" in sel:
                            order_col = "updated_at" if "updated_at" in cols else ("created_at" if "created_at" in cols else "id")
                            rows = cur.execute(f"SELECT {', '.join(sel)} FROM threads ORDER BY {order_col} DESC LIMIT ?", (max(limit * 2, 80),)).fetchall()
                            for rec in rows:
                                d = dict(zip(sel, rec))
                                sid = str(d.get("id") or "").strip()
                                if not sid:
                                    continue
                                entry = by_id.get(sid) or {"id": sid, "engine": "codex", "title": sid, "cwd": "", "updatedAt": "", "source": "state_sqlite"}
                                if d.get("title"):
                                    clean_t = _strip_modot_preamble(str(d["title"]))
                                    if clean_t and not _is_codex_boilerplate(clean_t):
                                        entry["title"] = clean_t[:120]
                                if d.get("cwd"):
                                    entry["cwd"] = _clean_win_path(d["cwd"])
                                if d.get("updated_at"):
                                    entry["updatedAt"] = d["updated_at"]
                                if d.get("rollout_path"):
                                    entry["rolloutPath"] = _clean_win_path(d["rollout_path"])
                                if d.get("git_branch"):
                                    entry["branch"] = str(d["git_branch"])
                                by_id[sid] = entry
                finally:
                    conn.close()
            except Exception:
                pass

        # 3. 兜底扫描最近 rollout-*.jsonl 文件
        sessions_dir = codex_home / "sessions"
        if sessions_dir.is_dir():
            rollouts = sorted(sessions_dir.rglob("rollout-*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
            for rf in rollouts[: max(limit, 40)]:
                m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", rf.name, re.I)
                sid = m.group(1) if m else rf.stem
                if sid not in by_id:
                    by_id[sid] = {
                        "id": sid,
                        "engine": "codex",
                        "title": rf.stem[:80],
                        "cwd": "",
                        "updatedAt": rf.stat().st_mtime,
                        "rolloutPath": str(rf),
                        "source": "rollout_file",
                    }
                elif not by_id[sid].get("rolloutPath"):
                    by_id[sid]["rolloutPath"] = str(rf)

        items = list(by_id.values())
        for it in items:
            if it.get("cwd"):
                it["cwd"] = _clean_win_path(it["cwd"])
        if cwd and cwd.strip():
            want = _norm_dir(_clean_win_path(cwd))
            items = [it for it in items if not it.get("cwd") or _norm_dir(it["cwd"]) == want]

        def _sort_key(it: dict[str, Any]) -> tuple[int, str]:
            u = it.get("updatedAt")
            if isinstance(u, (int, float)):
                return (1, f"{float(u):020.3f}")
            return (0, str(u or ""))

        items.sort(key=_sort_key, reverse=True)
        top = items[:limit]
        for it in top:
            title_now = _strip_modot_preamble(str(it.get("title") or ""))
            if not title_now or _RE_UUID_ONLY.match(title_now) or _is_codex_boilerplate(title_now):
                rf = Path(it["rolloutPath"]) if it.get("rolloutPath") else None
                if rf and rf.is_file():
                    extracted = _extract_codex_rollout_title(rf)
                    if extracted:
                        it["title"] = extracted
                        continue
            elif title_now != it.get("title"):
                it["title"] = title_now[:120]
        return top

    def read_local_session_preview(self, session_id: str, *, limit: int = 24) -> dict[str, Any]:
        sessions = self.list_local_sessions(limit=200)
        hit = next((s for s in sessions if s["id"] == session_id), None)
        rf_path = Path(hit["rolloutPath"]) if (hit and hit.get("rolloutPath")) else None
        if not rf_path or not rf_path.is_file():
            sessions_dir = _codex_home() / "sessions"
            if sessions_dir.is_dir():
                matches = list(sessions_dir.rglob(f"*{session_id}*.jsonl"))
                if matches:
                    rf_path = matches[0]
        if not rf_path or not rf_path.is_file():
            return {"ok": False, "error": "未在本机 .codex/sessions 目录找到该会话的记录文件"}
        messages: list[dict[str, str]] = []
        # 有界读取尾部 2MB，杜绝数 GB rollout 文件导致内存溢出
        for raw in _read_tail_lines(rf_path, max_bytes=2 * 1024 * 1024, max_lines=max(limit * 16, 400)):
            if not raw.strip() or len(raw) > 512_000:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
            role = payload.get("role")
            if role in {"user", "assistant"}:
                content = payload.get("content")
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    parts = [str(c.get("text") or "") for c in content if isinstance(c, dict) and c.get("text")]
                    text = "\n".join(parts)
                cleaned = _strip_modot_preamble(text) if role == "user" else text.strip()
                if not cleaned or (role == "user" and _is_codex_boilerplate(cleaned)):
                    continue
                messages.append({"role": role, "text": cleaned[:1200]})
        title = _strip_modot_preamble(str((hit or {}).get("title") or ""))
        if not title or _RE_UUID_ONLY.match(title) or _is_codex_boilerplate(title):
            first_user = next((m["text"].splitlines()[0].strip()[:90] for m in messages if m["role"] == "user" and m["text"].strip()), "")
            title = first_user or session_id
        return {
            "ok": True,
            "engine": "codex",
            "sessionId": session_id,
            "title": title,
            "cwd": _clean_win_path((hit or {}).get("cwd") or ""),
            "messageCount": len(messages),
            "messages": messages[-limit:],
        }
