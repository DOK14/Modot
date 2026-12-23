#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google Antigravity (AGY) CLI 薄适配器（基于统一 ACP 薄底座 + stream-json IR + 工作区 MCP 注入）。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from .acp_base import acp_list_sessions, normalize_acp_cwd
from .common import (
    CliEngineAdapter, IS_WINDOWS, _DEFAULT_MODELS, _canonical_cwd, _ce_attr,
    _classify_tool_kind, _format_reset_countdown, _human_tool_title, _norm_dir,
    _run_quick_cmd, _wrap_windows_argv, detect_executable, ensure_subprocess_env,
    ir_attention, ir_message, ir_session, ir_step, ir_thought, ir_usage, load_config,
)
from .workspace_diff import _kill_process_tree

_AGY_MCP_LOCKS_GUARD = threading.Lock()
_AGY_MCP_LOCKS: dict[str, threading.Lock] = {}


def _agy_workspace_lock(cwd: Path) -> threading.Lock:
    key = _norm_dir(str(cwd))
    with _AGY_MCP_LOCKS_GUARD:
        lock = _AGY_MCP_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AGY_MCP_LOCKS[key] = lock
        return lock


def _ensure_git_info_exclude(root: Path, patterns: tuple[str, ...]) -> None:
    """将临时 MCP 配置文件加入本地 `.git/info/exclude`（绝不修改受跟踪的 `.gitignore`），防止 `MODOT_MCP_TOKEN` 出现在 `git status` 或被误提交。"""
    try:
        git_marker = root / ".git"
        git_dir: Path | None = None
        if git_marker.is_dir():
            git_dir = git_marker
        elif git_marker.is_file():
            raw = git_marker.read_text(encoding="utf-8", errors="replace").strip()
            if raw.lower().startswith("gitdir:"):
                gd = Path(raw.split(":", 1)[1].strip())
                gd = gd if gd.is_absolute() else (root / gd).resolve()
                # Worktree 的 exclude 位于主仓库 common gitdir 的 info/exclude
                common_dir = gd.parent.parent if gd.parent.name == "worktrees" else gd
                if common_dir.is_dir():
                    git_dir = common_dir
        if git_dir is None:
            return
        info_dir = git_dir / "info"
        info_dir.mkdir(parents=True, exist_ok=True)
        excl = info_dir / "exclude"
        existing = excl.read_text(encoding="utf-8", errors="replace").splitlines() if excl.is_file() else []
        existing_set = {ln.strip() for ln in existing}
        to_add = [p for p in patterns if p not in existing_set]
        if to_add:
            prefix = ("\n" if existing and existing[-1].strip() else "")
            if "# Modot ephemeral MCP config (local exclude)" not in existing_set:
                block = prefix + "# Modot ephemeral MCP config (local exclude)\n" + "\n".join(to_add) + "\n"
            else:
                block = prefix + "\n".join(to_add) + "\n"
            with excl.open("a", encoding="utf-8") as fh:
                fh.write(block)
    except OSError:
        pass


def _deep_merge_json(dst: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(dst)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_json(out[k], v)
        else:
            out[k] = v
    return out


def prepare_workspace_json_overlay(
    cwd: str | Path,
    rel_path: str,
    patch: dict[str, Any],
    *,
    exclude_patterns: tuple[str, ...] | None = None,
) -> Callable[[], None] | None:
    """线程安全地将临时 JSON 覆盖项（MCP / 推理配置）合并写入 `<workspace>/<rel_path>`，并写入 `.git/info/exclude`，轮次结束原样还原。"""
    if not cwd or not rel_path or not isinstance(patch, dict) or not patch:
        return None
    root = Path(cwd)
    if not root.is_dir():
        return None
    norm_rel = str(rel_path).replace("\\", "/")
    while norm_rel.startswith("./"):
        norm_rel = norm_rel[2:]
    norm_rel = norm_rel.lstrip("/")
    _ensure_git_info_exclude(root, exclude_patterns or (norm_rel,))
    lock = _agy_workspace_lock(root)
    cfg_path = root / norm_rel
    parent_dir = cfg_path.parent
    with lock:
        dir_existed = parent_dir.is_dir()
        file_existed = cfg_path.is_file()
        orig_bytes = cfg_path.read_bytes() if file_existed else None
        existing_obj: dict[str, Any] = {}
        if orig_bytes is not None:
            try:
                parsed = json.loads(orig_bytes.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    existing_obj = parsed
            except ValueError:
                existing_obj = {}
        merged = _deep_merge_json(existing_obj, patch)
        parent_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _cleanup() -> None:
        with lock:
            try:
                if file_existed and orig_bytes is not None:
                    cfg_path.write_bytes(orig_bytes)
                else:
                    cfg_path.unlink(missing_ok=True)
                    if not dir_existed and parent_dir != root and parent_dir.is_dir():
                        try:
                            if not any(parent_dir.iterdir()):
                                parent_dir.rmdir()
                        except OSError:
                            pass
            except OSError:
                pass

    return _cleanup


def _prepare_agy_workspace_mcp(
    cwd: str | Path,
    mcp_bridge_cmd: list[str],
    mcp_bridge_env: dict[str, str] | None,
) -> Callable[[], None] | None:
    """按 Antigravity 官方文档将 Modot Local MCP 临时注入 `<workspace>/.agents/mcp_config.json`，轮次结束前原样还原并清理。"""
    root = Path(cwd)
    if not root.is_dir():
        return None
    _ensure_git_info_exclude(root, (".agents/mcp_config.json", ".mcp.json"))
    lock = _agy_workspace_lock(root)
    agents_dir = root / ".agents"
    cfg_path = agents_dir / "mcp_config.json"
    with lock:
        dir_existed = agents_dir.is_dir()
        file_existed = cfg_path.is_file()
        orig_bytes = cfg_path.read_bytes() if file_existed else None
        existing_obj: dict[str, Any] = {}
        if orig_bytes is not None:
            try:
                parsed = json.loads(orig_bytes.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    existing_obj = parsed
            except ValueError:
                existing_obj = {}
        servers = dict(existing_obj.get("mcpServers") or {}) if isinstance(existing_obj.get("mcpServers"), dict) else {}
        servers["modot"] = {
            "command": mcp_bridge_cmd[0],
            "args": list(mcp_bridge_cmd[1:]),
            "env": dict(mcp_bridge_env or {}),
        }
        merged = dict(existing_obj, mcpServers=servers)
        agents_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def _cleanup() -> None:
        with lock:
            try:
                if file_existed and orig_bytes is not None:
                    cfg_path.write_bytes(orig_bytes)
                else:
                    cfg_path.unlink(missing_ok=True)
                    if not dir_existed and agents_dir.is_dir():
                        try:
                            if not any(agents_dir.iterdir()):
                                agents_dir.rmdir()
                        except OSError:
                            pass
            except OSError:
                pass

    return _cleanup


def _agy_acp_local_path(raw_cwd: Any) -> str:
    return normalize_acp_cwd(raw_cwd)


def _agy_acp_list_sessions(exe_path: str, *, cwd: str = "", limit: int = 40, timeout: float = 4.5) -> list[dict[str, Any]] | None:
    """复用统一 ACP 薄底座（JSON-RPC 2.0 `initialize` + `session/list`）列出 AGY 本机会话。"""
    if not exe_path:
        return None
    argv = _wrap_windows_argv([
        exe_path, "acp", "--app-data-dir", "antigravity",
        "--disable-telemetry", "--include-default-customizations=false",
        "--log-file", os.devnull,
    ])
    return acp_list_sessions(
        argv,
        engine_id="agy",
        source_tag="agy_acp",
        cwd=cwd,
        limit=limit,
        timeout=timeout,
        env=ensure_subprocess_env(exe_path),
        kill_fn=_kill_process_tree,
    )


_RE_AGY_CONV_ROW = re.compile(
    r"^(?P<id>[0-9a-fA-F-]{8,64})\s+"
    r"(?P<size>\d+(?:\.\d+)?\s*[KMGT]?B)\s+"
    r"(?P<modified>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)\s+"
    r"(?P<status>active|idle|\S+)\s+"
    r"(?P<title>.+)$"
)


def _parse_agy_conversations_list_text(text: str, *, limit: int = 40) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in (text or "").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("ID ") or ln.startswith("Saved conversations"):
            continue
        m = _RE_AGY_CONV_ROW.match(ln)
        if not m:
            continue
        rows.append({
            "id": m.group("id").strip(),
            "engine": "agy",
            "title": m.group("title").strip()[:120],
            "cwd": "",
            "updatedAt": m.group("modified").strip(),
            "status": m.group("status").strip(),
            "size": m.group("size").strip(),
            "source": "agy_conversations_list",
        })
        if len(rows) >= limit:
            break
    return rows


_AGY_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
_AGY_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<tier>none|minimal|low|medium|high|xhigh|max)$", re.I)


def _annotate_agy_model_efforts(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """根据 `agy models` 真实返回的带后缀模型族，自动生成每个模型的兄弟档位映射（effortTierMap），既兼容原生 slug 又支持精确按模型切强度且绝不触发 --effort 冲突。"""
    tiers_by_base: dict[str, dict[str, str]] = {}
    for row in models:
        mid = str(row.get("id") or "").strip()
        if not mid or "orchestrator" in mid.lower():
            continue
        m = _AGY_SUFFIX_RE.match(mid)
        if m:
            base = m.group("base").lower()
            tier = m.group("tier").lower()
            tiers_by_base.setdefault(base, {})[tier] = mid

    enriched: list[dict[str, Any]] = []
    for row in models:
        item = dict(row)
        mid = str(item.get("id") or "").strip()
        if "orchestrator" in mid.lower():
            item["efforts"] = []
            enriched.append(item)
            continue
        m = _AGY_SUFFIX_RE.match(mid)
        if m:
            base = m.group("base").lower()
            tier = m.group("tier").lower()
            tmap = tiers_by_base.get(base) or {tier: mid}
            ordered = [t for t in _AGY_EFFORT_ORDER if t in tmap]
            item["effortEmbedded"] = True
            item["embeddedEffort"] = tier
            item["efforts"] = ordered
            item["effortTierMap"] = {t: tmap[t] for t in ordered}
        else:
            item["efforts"] = ["none", "low", "medium", "high", "xhigh", "max"]
        enriched.append(item)
    return enriched


def _parse_agy_models_output(text: str) -> list[dict[str, Any]]:
    """解析 `agy models` 输出（同时兼容纯文本列表与潜在 JSON，并按模型族补齐档位映射）。"""
    raw = (text or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
        rows = data if isinstance(data, list) else data.get("models") if isinstance(data, dict) else []
        parsed = [
            {"id": str(r.get("id") or r.get("slug") or r.get("name")), "label": str(r.get("label") or r.get("name") or r.get("id"))}
            for r in rows
            if isinstance(r, dict) and (r.get("id") or r.get("slug") or r.get("name"))
        ]
        if parsed:
            return _annotate_agy_model_efforts(parsed)
    except ValueError:
        pass
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    slug_re = re.compile(r"\b((?:gemini|claude|gpt|orchestrator)[a-z0-9._-]{2,64})\b", re.I)
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or s.lower().startswith(("available models", "model ", "---", "===")):
            continue
        if "\t" in s:
            cols = [c.strip() for c in s.split("\t") if c.strip()]
            if cols:
                mid = re.sub(r"^[*•▸\-\s]+", "", cols[0]).strip()
                if mid and slug_re.search(mid) and mid.lower() not in seen:
                    seen.add(mid.lower())
                    label = cols[1] if len(cols) >= 2 else mid
                    out.append({"id": mid, "label": label[:80]})
                    continue
        m = slug_re.search(s)
        if not m:
            continue
        mid = m.group(1)
        if mid.lower() in seen:
            continue
        seen.add(mid.lower())
        cleaned = re.sub(r"^[*•▸\-\s]+", "", s)
        cols = [c.strip() for c in re.split(r"\s{2,}", cleaned) if c.strip()]
        label = cols[1] if len(cols) >= 2 else (cols[0] if cols else mid)
        out.append({"id": mid, "label": label[:80]})
    return _annotate_agy_model_efforts(out)


class AgyAdapter(CliEngineAdapter):
    """Google Antigravity CLI（`agy -p --output-format stream-json` + `--model` / `--effort` + 工作区 `.agents/mcp_config.json`）。"""

    engine_id = "agy"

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
        # 官方 `agy` CLI 无 `--mcp-config` 参数；MCP 通过官方工作区 `<workspace>/.agents/mcp_config.json` 临时注入并在轮次结束前清理还原
        argv = [exe_path, "--output-format", "stream-json"]
        if resume_session_id:
            argv.extend(["--conversation", resume_session_id])
        m_clean = (model or "").strip()
        if m_clean:
            argv.extend(["--model", m_clean])
        # AGY 模型 slug 若已内置档位后缀（如 gemini-4-neon-high）或为 Orchestrator，绝不可同时传 --effort（否则官方 CLI 会报 conflicts）
        model_has_effort = bool(
            re.search(r"-(?:none|minimal|low|medium|high|xhigh|max)$", m_clean, re.I)
            or "orchestrator" in m_clean.lower()
        )
        if effort and effort.strip().lower() in {"none", "low", "medium", "high", "xhigh", "max"} and not model_has_effort:
            argv.extend(["--effort", effort.strip().lower()])
        pm = str(permission_mode or "workspace").lower()
        if pm == "readonly":
            argv.extend(["--mode", "plan", "--sandbox"])
        elif pm == "ask":
            argv.append("--sandbox")
        elif pm in {"workspace", "auto"}:
            # 「帮我批准」对应官方 `--mode auto --sandbox`：在沙箱内自动放行常规读取/编辑/安全命令，
            # 避免 `--mode accept-edits` 在无头模式下直接拒绝所有 Bash/run_command 调用。
            argv.extend(["--mode", "auto", "--sandbox"])
        elif pm == "full":
            argv.append("--dangerously-skip-permissions")

        if mcp_bridge_cmd and cwd:
            hook = _prepare_agy_workspace_mcp(cwd, mcp_bridge_cmd, mcp_bridge_env)
            if hook is not None and cleanup_hooks is not None:
                cleanup_hooks.append(hook)
                # 使用隔离内嵌 server，确保每轮重新加载本工作区 `.agents/mcp_config.json` 与一次性令牌
                argv.append("--no-server")
            # 若工作目录为 Git Worktree（`.git` 是指向主仓库 `.git/worktrees/...` 的指针文件），
            # 通过官方 `--add-dir` 将主仓库 `.git` 目录加入沙箱可见范围，避免 AGY 沙箱内 `git branch/status` 报 gitfile 无效。
            try:
                git_ptr = Path(cwd) / ".git"
                if git_ptr.is_file():
                    raw_ptr = git_ptr.read_text(encoding="utf-8", errors="replace").strip()
                    if raw_ptr.lower().startswith("gitdir:"):
                        gd_raw = raw_ptr.split(":", 1)[1].strip()
                        gd_path = Path(gd_raw) if Path(gd_raw).is_absolute() else (Path(cwd) / gd_raw)
                        gd_resolved = gd_path.resolve()
                        common_git = gd_resolved.parent.parent if gd_resolved.parent.name == "worktrees" else gd_resolved
                        if common_git.is_dir():
                            argv.extend(["--add-dir", str(common_git)])
            except OSError:
                pass
            # 若本会话有已上传的附件目录，通过官方 `--add-dir` 仅放行当前会话自己的附件目录，避免 AGY 沙箱读不到当轮上传的图片/文件
            for extra_d in (extra_read_dirs or ()):
                try:
                    ed_path = Path(extra_d).resolve()
                    if ed_path.is_dir():
                        argv.extend(["--add-dir", str(ed_path)])
                except OSError:
                    pass
            # 通过官方单次会话 `--settings` 仅放行 `mcp(modot/*)`（绝不修改用户全局 settings.json），
            # 防止 `agy -p --sandbox` 无头模式直接静默拒绝 Modot MCP；高危写/审批仍由 Modot 后端 permissions.authorize() 强制把关。
            if pm != "full":
                sf = Path(tempfile.gettempdir()) / f"modot-agy-settings-{uuid.uuid4().hex[:12]}.json"
                sf.write_text(
                    json.dumps({"permissions": {"allow": ["mcp(modot/*)"]}}, ensure_ascii=False),
                    encoding="utf-8",
                )
                if temp_files is not None:
                    temp_files.append(sf)
                argv.extend(["--settings", str(sf)])

        argv.extend(["-p", prompt])
        return _wrap_windows_argv(argv), None

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        etype = str(obj.get("event") or obj.get("type") or "").lower()
        events: list[dict[str, Any]] = []
        sid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")

        # ── 官方 `agy --output-format stream-json` NDJSON 事件：`init` / `step_update` / `result` ──
        if etype == "init":
            if sid:
                events.append(ir_session(str(sid)))
            return events

        if etype == "step_update" and isinstance(obj.get("step_update"), dict):
            su = obj["step_update"]
            su_sid = su.get("conversation_id") or sid
            if su_sid:
                events.append(ir_session(str(su_sid)))
            st_type = str(su.get("step_type") or "").lower()
            raw_state = str(su.get("state") or "").upper()
            is_failed_state = raw_state in {"ERROR", "FAILED", "CANCELLED", "DENIED", "TIMEOUT"}
            st_state = "completed" if raw_state == "DONE" else ("failed" if is_failed_state else "running")
            st_idx = str(su.get("step_index") if su.get("step_index") is not None else "")
            if st_type == "agent_response":
                th_delta = su.get("thought_delta")
                th_block = su.get("thinking")
                if th_delta is not None and str(th_delta) != "":
                    events.append(ir_thought(str(th_delta), delta=True))
                elif th_block is not None and str(th_block) != "":
                    events.append(ir_thought(str(th_block), delta=(st_state != "completed")))
                delta_txt = su.get("text_delta") or ""
                if delta_txt:
                    events.append(ir_message(str(delta_txt), delta=True))
                # 官方 `agy stream-json` 的每个 agent_response DONE 步骤携带单次真实上下文占用；
                # 最终 `result.usage` 是整轮所有步骤的计费累加和（多步会远超窗口），故优先以最后一步为准。
                su_usage = su.get("usage") if isinstance(su.get("usage"), dict) else None
                if su_usage and st_state == "completed":
                    events.append(ir_usage(
                        input_tokens=su_usage.get("input_tokens") or su_usage.get("prompt_tokens") or 0,
                        output_tokens=su_usage.get("output_tokens") or su_usage.get("completion_tokens") or 0,
                        cached_tokens=su_usage.get("cache_read_tokens") or su_usage.get("cached_tokens") or 0,
                        reasoning_tokens=su_usage.get("thinking_tokens") or su_usage.get("reasoning_tokens") or su_usage.get("thought_tokens") or 0,
                        is_step_snapshot=True,
                    ))
                return events
            if st_type in {"tool", "subagent"} or su.get("tool_name"):
                info_obj = su.get("tool_info") or su.get("subagent_info") or {}
                tname = str(su.get("tool_name") or (info_obj.get("name") if isinstance(info_obj, dict) else "") or st_type or "tool")
                params = (info_obj.get("parameters") or info_obj.get("arguments")) if isinstance(info_obj, dict) else None
                step_args = params if isinstance(params, dict) else None
                # 拆包 AGY 的 `call_mcp_tool`（ServerName=modot, ToolName=modot_*），还原真实 Modot MCP 工具名与参数，
                # 让前端时间线不再把所有跨会话派单/子会话回执笼统归入「其他操作」。
                eff_tname = tname
                eff_args = step_args
                if tname.lower() == "call_mcp_tool" and isinstance(step_args, dict):
                    mcp_tn = str(step_args.get("ToolName") or step_args.get("tool_name") or "").strip()
                    if mcp_tn:
                        eff_tname = mcp_tn
                        inner_a = step_args.get("Arguments") if isinstance(step_args.get("Arguments"), dict) else None
                        if inner_a is not None:
                            eff_args = inner_a
                if isinstance(info_obj, dict):
                    raw_err = info_obj.get("error")
                    raw_out = info_obj.get("output") if info_obj.get("output") is not None else info_obj.get("result")
                    if raw_out is not None:
                        detail = json.dumps(raw_out, ensure_ascii=False)[:4000] if isinstance(raw_out, (dict, list)) else str(raw_out)[:4000]
                    elif raw_err is not None:
                        detail = json.dumps(raw_err, ensure_ascii=False)[:4000] if isinstance(raw_err, (dict, list)) else str(raw_err)[:4000]
                    else:
                        detail = json.dumps(info_obj, ensure_ascii=False)[:2000]
                    is_err = bool(is_failed_state or info_obj.get("is_error") or raw_err)
                else:
                    detail = str(info_obj)[:2000]
                    is_err = bool(is_failed_state)
                events.append(ir_step(
                    _human_tool_title(eff_tname, eff_args, prefix="AGY · "),
                    kind=_classify_tool_kind(eff_tname),
                    state="failed" if (is_err and st_state != "running") else st_state,
                    detail=detail,
                    step_id=st_idx,
                    ok=not is_err,
                    tool=eff_tname,
                    args=eff_args,
                ))
                return events
            return events

        if etype == "result" and isinstance(obj.get("result"), dict):
            res = obj["result"]
            r_sid = res.get("conversation_id") or sid
            if r_sid:
                events.append(ir_session(str(r_sid)))
            resp_txt = res.get("response") or ""
            if resp_txt:
                events.append(ir_message(str(resp_txt), delta=False))
            status_str = str(res.get("status") or "").upper()
            denied_actions = res.get("denied_actions") if isinstance(res.get("denied_actions"), list) else []
            if res.get("error") or (status_str and status_str != "SUCCESS"):
                events.append(ir_attention(str(res.get("error") or f"AGY 执行结束状态：{status_str}")))
            elif denied_actions:
                denied_names = [
                    str(d.get("display_name") or d.get("action") or "tool")
                    for d in denied_actions
                    if isinstance(d, dict)
                ]
                denied_desc = "、".join(denied_names[:4]) or "受限工具"
                events.append(ir_attention(
                    f"AGY 在当前权限档位下被拒绝执行动作（{denied_desc}），无头模式无法弹出终端确认；"
                    "请将该会话切换为「帮我批准」或「完全访问权限」（若需读写当前工作区外路径，请先将该目录作为项目打开）。",
                    level="error" if not resp_txt else "warning",
                ))
            usage = res.get("usage") if isinstance(res.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
                    output_tokens=usage.get("output_tokens") or usage.get("completion_tokens") or 0,
                    cached_tokens=usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0,
                    reasoning_tokens=usage.get("thinking_tokens") or usage.get("reasoning_tokens") or usage.get("thought_tokens") or 0,
                    model_id=str(res.get("model") or ""),
                    prompt_includes_cached=False,
                    is_cumulative=True,
                ))
            return events

        # ── 兼容事件分支（旧版/测试/通用 JSON） ──
        if sid:
            events.append(ir_session(str(sid)))
        if etype in {"thought", "thinking", "reasoning"}:
            txt = obj.get("delta")
            if txt is None:
                txt = obj.get("text")
            if txt is None:
                txt = obj.get("content")
            if txt is not None and str(txt) != "":
                is_delta = ("delta" in obj) or str(obj.get("subtype") or "").lower() == "delta"
                events.append(ir_thought(str(txt), delta=is_delta))
            return events
        if etype in {"tool_use", "tool_call", "action", "subagent"}:
            tname = str(obj.get("name") or obj.get("tool") or etype)
            events.append(ir_step(
                f"AGY · {tname}",
                kind=_classify_tool_kind(tname),
                state=str(obj.get("state") or "running"),
                detail=json.dumps(obj.get("input") or obj.get("arguments") or "", ensure_ascii=False)[:800],
                step_id=str(obj.get("id") or ""),
                tool=tname,
            ))
            return events
        if etype in {"tool_result", "action_result"}:
            tname = str(obj.get("name") or obj.get("tool") or "工具回执")
            events.append(ir_step(
                f"AGY · {tname}",
                kind=_classify_tool_kind(tname),
                state="completed",
                detail=str(obj.get("output") or obj.get("content") or "")[:800],
                step_id=str(obj.get("id") or obj.get("tool_use_id") or ""),
                ok=not bool(obj.get("is_error") or obj.get("error")),
                tool=tname,
            ))
            return events
        if etype in {"text", "message", "assistant", "content_delta", "result"}:
            txt = obj.get("text") or obj.get("delta") or obj.get("result") or obj.get("response") or obj.get("content") or ""
            if isinstance(txt, list):
                txt = "".join(str(p.get("text") or "") for p in txt if isinstance(p, dict))
            if txt:
                events.append(ir_message(str(txt), delta=(etype in {"text", "content_delta"})))
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
            if usage:
                events.append(ir_usage(
                    input_tokens=usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
                    output_tokens=usage.get("output_tokens") or usage.get("completion_tokens") or 0,
                    cached_tokens=usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0,
                    reasoning_tokens=usage.get("thinking_tokens") or usage.get("reasoning_tokens") or usage.get("thought_tokens") or 0,
                    is_cumulative=(etype == "result"),
                ))
            return events
        if etype in {"usage", "turn_end", "done"}:
            usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
            if any(k in usage for k in ("input_tokens", "output_tokens", "prompt_tokens")):
                events.append(ir_usage(
                    input_tokens=usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
                    output_tokens=usage.get("output_tokens") or usage.get("completion_tokens") or 0,
                    cached_tokens=usage.get("cache_read_tokens") or usage.get("cached_tokens") or 0,
                    reasoning_tokens=usage.get("thinking_tokens") or usage.get("reasoning_tokens") or usage.get("thought_tokens") or 0,
                ))
            return events
        if etype == "error":
            events.append(ir_attention(str(obj.get("error") or obj.get("message") or "AGY CLI 执行失败")))
            return events
        if not events:
            events.append(ir_step(f"AGY · {etype or 'event'}", kind="raw", detail=json.dumps(obj, ensure_ascii=False)[:500]))
        return events

    def official_auth_command(self, exe_path: str, action: str) -> list[str]:
        if action == "logout":
            return [exe_path, "logout"]
        return [exe_path, "login"]

    def check_auth_status(self, exe_path: str) -> dict[str, Any] | None:
        if not exe_path:
            return None
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "login", "--status"]), exe_path=exe_path, timeout=6.0)
        if rc == 0:
            return {"authenticated": True, "source": "agy_login_status", "detail": (out or "").strip()[:200]}
        if rc == 1:
            return {"authenticated": False, "source": "agy_login_status", "detail": (err or out or "尚未登录").strip()[:200]}
        return None

    def query_quota(self, exe_path: str) -> dict[str, Any]:
        if not exe_path:
            return {"available": False, "source": "not_installed", "note": "尚未检测到 agy 可执行文件"}
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, err = run_cmd(_wrap_windows_argv([exe_path, "usage", "--json"]), exe_path=exe_path, timeout=12.0)
        if rc == 0 and out.strip():
            try:
                parsed = json.loads(out)
                cmd_data = (parsed.get("command") or {}).get("data") if isinstance(parsed, dict) else None
                raw_groups = cmd_data.get("groups") if isinstance(cmd_data, dict) else None
                groups: list[dict[str, Any]] = []
                if isinstance(raw_groups, list):
                    for g in raw_groups:
                        if not isinstance(g, dict):
                            continue
                        buckets: list[dict[str, Any]] = []
                        for b in g.get("buckets") or []:
                            if not isinstance(b, dict):
                                continue
                            frac = b.get("remaining_fraction")
                            rem_pct = max(0, min(100, round(float(frac) * 100))) if isinstance(frac, (int, float)) else None
                            win = str(b.get("window") or "").lower()
                            label = "周额度" if win == "weekly" else ("5 小时额度" if win == "5h" else str(b.get("name") or win or "额度"))
                            iso_r, cd = _format_reset_countdown(b.get("reset_time"))
                            buckets.append({
                                "id": str(b.get("id") or ""),
                                "window": win,
                                "label": label,
                                "remainingPercent": rem_pct,
                                "resetAt": iso_r,
                                "resetIn": cd,
                                "description": str(b.get("description") or ""),
                            })
                        groups.append({
                            "name": str(g.get("name") or "模型组"),
                            "description": str(g.get("description") or ""),
                            "buckets": buckets,
                        })
                return {
                    "available": True,
                    "source": "agy_usage_json",
                    "description": str((cmd_data or {}).get("description") or "") if isinstance(cmd_data, dict) else "",
                    "groups": groups,
                    "fetchedAt": time.time(),
                    "raw": parsed,
                }
            except ValueError:
                return {"available": True, "source": "agy_usage_text", "text": out.strip()[:1200]}
        return {"available": False, "source": "agy_usage_failed", "note": (err or out or "agy usage 查询未返回数据").strip()[:300]}

    def resolve_context_window(self, model: str = "") -> tuple[int, str]:
        m = str(model or "").strip().lower()
        if "claude" in m:
            return (1_000_000 if "1m" in m else 200_000), "known_model"
        if "gpt" in m or "o3" in m or "o4" in m:
            return 400_000, "known_model"
        return 1_000_000, "known_model"

    def list_models(self, exe_path: str) -> list[dict[str, str]]:
        # 官方 `agy models` 输出文本表（不支持 `--json`），解析同时兼容纯文本与 JSON
        if exe_path:
            run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
            rc, out, _ = run_cmd(_wrap_windows_argv([exe_path, "models"]), exe_path=exe_path, timeout=6.0)
            if rc == 0 and out.strip():
                parsed = _parse_agy_models_output(out)
                if parsed:
                    return parsed
        return list(_DEFAULT_MODELS["agy"])

    def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = "") -> list[dict[str, Any]]:
        exe = exe_path
        if not exe:
            cfg = load_config()
            ecfg = (cfg.get("engines") or {}).get("agy") or {}
            det_exe = _ce_attr("detect_executable", detect_executable)
            exe, _ = det_exe("agy", configured_path=str(ecfg.get("executablePath") or ""))

        # 优先走官方 `agy acp`（`session/list`，含精准 cwd 与标题）
        if exe:
            acp_list = _ce_attr("_agy_acp_list_sessions", _agy_acp_list_sessions)
            acp_rows = acp_list(exe, cwd=cwd, limit=limit)
            if acp_rows is not None:
                return acp_rows
            # 其次走官方 `agy conversations list --limit <N>`（只读、不依赖内部缓存格式）
            run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
            rc, out, _ = run_cmd(
                _wrap_windows_argv([exe, "conversations", "list", "--limit", str(max(1, int(limit)))]),
                exe_path=exe,
                timeout=8.0,
            )
            if rc == 0 and out.strip():
                conv_rows = _parse_agy_conversations_list_text(out, limit=limit)
                if conv_rows:
                    return conv_rows

        # 合规保守策略：AGY 本机会话清单严格只走官方 `agy acp` / `agy conversations list` 子命令，不触碰内部缓存目录
        return []
