#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot 通用外部 CLI 引擎底座协调层（兼容门面 + 运行期编排；各引擎适配已按职责拆入 `loop/engines/`）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import _socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid
from typing import Any, Callable

from . import modot_mcp_server as MODOT_MCP
from . import workbench as W
from .core_runtime import mcp_server_command, tool_python
from .engines.acp_base import (
    AcpStdioClient, acp_list_sessions, normalize_acp_cwd, translate_acp_notification,
)
from .engines.common import (
    COMMON_FAILURE_RULES, CliEngineAdapter, ENGINE_IDS, FAILURE_CATEGORIES,
    FAILURE_CATEGORY_RETRYABLE, FailureCategory, FailureClassification,
    FailureRule, IS_MACOS, IS_WINDOWS, _ASYNC_BACKGROUND_TOOLS,
    _CREATE_NEW_CONSOLE, _CREATE_NO_WINDOW, _DEFAULT_MODELS, _EFFORT_OPTIONS,
    _ENGINE_META, _MCP_SESSION_TOKENS, _MCP_TOKENS_LOCK, _PROBE_CACHE,
    _PROBE_CACHE_LOCK, _PROBE_STALE_MAX_SEC, _PROBE_TTL_SEC, _QUOTA_CACHE,
    _QUOTA_CACHE_LOCK, _QUOTA_STALE_MAX_SEC, _QUOTA_TTL_SEC,
    _VERSION_PROBE_CACHE, _VERSION_PROBE_CACHE_LOCK,
    _VERSION_PROBE_MAX_TIMEOUT_SEC, _VERSION_PROBE_TTL_SEC,
    _WAIT_CAPABLE_TOOLS, _all_roster_presets, _builtin_roster_presets,
    _candidate_executables, _canonical_cwd, _classify_tool_kind,
    _default_config, _dir_in_path, _format_reset_countdown, _human_tool_title,
    _is_async_background_tool, _is_wait_capable_tool, _modot_pythonpath,
    _norm_dir, _normalize_tool_name, _run_quick_cmd, _short_shell_label,
    _toml_str, _unwrap_nested_tool_call, _wrap_windows_argv,
    authorize_mcp_token, compare_cli_versions, config_path,
    configure_user_path, detect_executable, enabled_mcp_groups,
    ensure_subprocess_env, format_cli_version, ir_attention, ir_message,
    ir_session, ir_step, ir_thought, ir_usage, issue_run_mcp_token,
    load_config, parse_cli_version, read_user_path, register_mcp_session_token,
    revoke_mcp_session_token, revoke_run_mcp_token, save_config,
    update_mcp_token_run_id,
)
from .engines.workspace_diff import (
    _WS_SNAP_IGNORE_DIRS, _WS_SNAP_MAX_FILES, _WS_SNAP_MAX_FILE_BYTES, _WS_SNAP_RECORD_RE,
    _git_run_bytes, _is_modot_ephemeral_agy_mcp, _kill_process_tree, _line_diff_stats,
    _normalize_rel_path, _path_lookup_key, _read_bounded_file, _should_ignore_snapshot_rel,
    collect_worktree_diff, diff_workspace_snapshots, extract_copy_baselines_from_step,
    snapshot_workspace_files,
)
from .engines.codex import (
    CodexAdapter, _CODEX_BOILERPLATE_PREFIXES, _RE_UUID_ONLY, _clean_win_path,
    _extract_codex_rollout_title, _is_codex_boilerplate, _read_tail_lines,
    _strip_modot_preamble,
)
from .engines.agy import (
    AgyAdapter, _AGY_MCP_LOCKS, _AGY_MCP_LOCKS_GUARD, _RE_AGY_CONV_ROW,
    _agy_acp_list_sessions, _agy_acp_local_path, _agy_workspace_lock,
    _ensure_git_info_exclude, _parse_agy_conversations_list_text, _parse_agy_models_output,
    _prepare_agy_workspace_mcp, overlay_wait_controls, OverlayWaitStopped,
)
from .engines.workbuddy import (
    WorkBuddyAdapter, clear_workbuddy_auth_failure, is_workbuddy_auth_error_text,
    record_workbuddy_auth_failure,
)
from .engines.grok import GrokAdapter, _prepare_grok_workspace_mcp
from .engines.claude import ClaudeAdapter
from .engines.cursor import CursorAdapter
from .engines.gemini import GeminiAdapter
from .engines.copilot import CopilotAdapter
from .engines.kimi import KimiAdapter
from .engines.qwen import QwenAdapter
from .engines.opencode import OpenCodeAdapter
from .engines.qoder import QoderAdapter
from .engines.mcp_bridge import dispatch_mcp_call
from .engines.cockpit_routes import (
    _build_team_cockpit_payload, _enriched_warm_pool_status, route,
)

class GenericCliAdapter(CliEngineAdapter):
    """通用自定义 CLI 适配器（面向未来 Claude Code / Gemini CLI / OpenCode / 自研 CLI）。"""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.engine_id = str(spec.get("id") or "custom")
        self.spec = dict(spec)
        if isinstance(spec.get("versionArgs"), list) and spec["versionArgs"]:
            self.VERSION_ARGS = tuple(str(a) for a in spec["versionArgs"])
        raw_min = spec.get("minVersion")
        if isinstance(raw_min, (list, tuple)) and raw_min:
            try:
                self.MIN_CLI_VERSION = tuple(int(x) for x in raw_min)
            except (TypeError, ValueError):
                pass
        elif isinstance(raw_min, str) and raw_min.strip():
            parsed_min = parse_cli_version(raw_min)
            if parsed_min is not None:
                self.MIN_CLI_VERSION = parsed_min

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
        base_args = [str(a) for a in (self.spec.get("args") or [])]
        argv = [exe_path, *base_args]
        model_flag = str(self.spec.get("modelFlag") or "--model")
        if model and model_flag:
            argv.extend([model_flag, model])
        effort_flag = str(self.spec.get("effortFlag") or "")
        if effort and effort_flag:
            argv.extend([effort_flag, effort])
        resume_flag = str(self.spec.get("resumeFlag") or "")
        if resume_session_id and resume_flag:
            argv.extend([resume_flag, resume_session_id])
        prompt_flag = str(self.spec.get("promptFlag") or "-p")
        if prompt_flag == "-":
            return _wrap_windows_argv(argv), prompt
        argv.extend([prompt_flag, prompt])
        return _wrap_windows_argv(argv), None

    def _parse_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
        return AgyAdapter()._parse_json(obj)


_ADAPTER_CLASSES: dict[str, type[CliEngineAdapter]] = {
    "codex": CodexAdapter,
    "agy": AgyAdapter,
    "workbuddy": WorkBuddyAdapter,
    "grok": GrokAdapter,
    "claude": ClaudeAdapter,
    "cursor": CursorAdapter,
    "gemini": GeminiAdapter,
    "copilot": CopilotAdapter,
    "kimi": KimiAdapter,
    "qwen": QwenAdapter,
    "opencode": OpenCodeAdapter,
    "qoder": QoderAdapter,
}
_ADAPTERS: dict[str, CliEngineAdapter] = {k: cls() for k, cls in _ADAPTER_CLASSES.items()}


def get_adapter(engine_id: str, cfg: dict[str, Any] | None = None) -> CliEngineAdapter:
    eid = str(engine_id or "").strip().lower()
    cls = _ADAPTER_CLASSES.get(eid)
    if cls is not None:
        # 每次返回独立实例，确保多线程并发执行 WorkBuddy / Codex / AGY 暖轮次时互不串写流式状态
        return cls()
    c = cfg if isinstance(cfg, dict) else load_config()
    for custom in c.get("customEngines") or []:
        if str(custom.get("id") or "").lower() == eid:
            return GenericCliAdapter(custom)
    raise W.Problem("unknown_cli_engine", f"未识别的外部 CLI 引擎：{engine_id}", 404)


# ─────────────────────────── 引擎探测与状态汇总 ───────────────────────────

# 按引擎粒度串行化探测与额度查询（跨引擎仍并发）：
# 防止同一 CLI 在同一毫秒内被并发拉起多个鉴权子命令（如 status + models + ls + usage），
# 避免触发一次性轮换 Refresh Token 防重放吊销或冷启守护进程踩踏。
_ENGINE_PROBE_LOCKS_GUARD = threading.Lock()
_ENGINE_PROBE_LOCKS: dict[str, threading.RLock] = {}
_BG_REFRESH_LOCK = threading.Lock()
_PROBE_REFRESHING: set[str] = set()
_QUOTA_REFRESHING: set[str] = set()
_PROBE_REFRESH_FAIL_AT: dict[str, float] = {}
_QUOTA_REFRESH_FAIL_AT: dict[str, float] = {}
_BG_REFRESH_FAIL_COOLDOWN_SEC = 60.0


def _engine_probe_lock(engine_id: str) -> threading.RLock:
    eid = str(engine_id or "").strip().lower()
    with _ENGINE_PROBE_LOCKS_GUARD:
        lock = _ENGINE_PROBE_LOCKS.get(eid)
        if lock is None:
            lock = threading.RLock()
            _ENGINE_PROBE_LOCKS[eid] = lock
        return lock


def _schedule_quota_refresh(
    eid: str,
    exe: str = "",
    adapter: CliEngineAdapter | None = None,
    *,
    configured_path: str = "",
) -> bool:
    """按引擎去重拉起最多 1 个后台守护线程（持 `_engine_probe_lock(eid)`）异步刷新余量缓存；失败后进入冷却防止轮询风暴。"""
    key = str(eid or "").strip().lower()
    if not key:
        return False
    now = time.monotonic()
    with _BG_REFRESH_LOCK:
        if key in _QUOTA_REFRESHING:
            return True
        fail_at = _QUOTA_REFRESH_FAIL_AT.get(key)
        if fail_at is not None and (now - fail_at) < _BG_REFRESH_FAIL_COOLDOWN_SEC:
            return False
        _QUOTA_REFRESHING.add(key)

    def _worker() -> None:
        succeeded = False
        try:
            with _engine_probe_lock(key):
                with _QUOTA_CACHE_LOCK:
                    cur = _QUOTA_CACHE.get(key)
                    if cur and (time.monotonic() - cur[0]) < _QUOTA_TTL_SEC:
                        succeeded = True
                        return
                eff_exe = exe
                if not eff_exe:
                    eff_exe, _ = detect_executable(key, configured_path=configured_path)
                if not eff_exe:
                    return
                adp = adapter if adapter is not None else get_adapter(key, load_config())
                q_new = adp.query_quota(eff_exe)
                if isinstance(q_new, dict):
                    with _QUOTA_CACHE_LOCK:
                        prev = _QUOTA_CACHE.get(key)
                        prev_avail = bool(prev[1].get("available")) if (prev and isinstance(prev[1], dict)) else False
                        if prev_avail and q_new.get("available") is False:
                            # 保留旧有效快照不覆盖，同时进入失败冷却防止前端 2.5s 轮询风暴
                            succeeded = False
                        else:
                            _QUOTA_CACHE[key] = (time.monotonic(), dict(q_new))
                            succeeded = True
        except Exception:
            succeeded = False
        finally:
            with _BG_REFRESH_LOCK:
                _QUOTA_REFRESHING.discard(key)
                if succeeded:
                    _QUOTA_REFRESH_FAIL_AT.pop(key, None)
                else:
                    _QUOTA_REFRESH_FAIL_AT[key] = time.monotonic()

    threading.Thread(target=_worker, name=f"cli-quota-swr-{key}", daemon=True).start()
    return True


def _cached_quota_meta(
    eid: str,
    adapter: CliEngineAdapter,
    exe: str,
    *,
    force: bool = False,
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Stale-While-Revalidate 余量读取：返回 `(quota, stale, refreshing)`。"""
    if not exe:
        return None, False, False
    if force:
        with _BG_REFRESH_LOCK:
            _QUOTA_REFRESH_FAIL_AT.pop(eid, None)
    now = time.monotonic()
    if not force:
        with _QUOTA_CACHE_LOCK:
            hit = _QUOTA_CACHE.get(eid)
        if hit is not None:
            age = now - hit[0]
            if age < _QUOTA_TTL_SEC:
                return dict(hit[1]), False, False
            if age < _QUOTA_STALE_MAX_SEC:
                refreshing = _schedule_quota_refresh(eid, exe, adapter=adapter)
                return dict(hit[1]), True, refreshing
    with _engine_probe_lock(eid):
        now = time.monotonic()
        if not force:
            with _QUOTA_CACHE_LOCK:
                hit = _QUOTA_CACHE.get(eid)
            if hit is not None:
                age = now - hit[0]
                if age < _QUOTA_TTL_SEC:
                    return dict(hit[1]), False, False
                if age < _QUOTA_STALE_MAX_SEC:
                    refreshing = _schedule_quota_refresh(eid, exe, adapter=adapter)
                    return dict(hit[1]), True, refreshing
        q = adapter.query_quota(exe)
        if isinstance(q, dict):
            with _QUOTA_CACHE_LOCK:
                _QUOTA_CACHE[eid] = (time.monotonic(), dict(q))
            with _BG_REFRESH_LOCK:
                _QUOTA_REFRESH_FAIL_AT.pop(eid, None)
        return q, False, False


def _cached_quota(eid: str, adapter: CliEngineAdapter, exe: str, *, force: bool = False) -> dict[str, Any] | None:
    q, _, _ = _cached_quota_meta(eid, adapter, exe, force=force)
    return q


def get_engine_quota(engine_id: str, *, force: bool = False) -> dict[str, Any]:
    """轻量按引擎独立余量查询：仅查余量（不跑 `--version`/auth/models/sessions），默认走 SWR 毫秒返回。"""
    cfg = load_config()
    eid = str(engine_id or "").strip().lower()
    ecfg = (cfg.get("engines") or {}).get(eid) or {}
    if not ecfg:
        custom = next((c for c in (cfg.get("customEngines") or []) if str(c.get("id") or "").lower() == eid), None)
        if custom:
            ecfg = custom
    adapter = get_adapter(eid, cfg)
    configured_path = str(ecfg.get("executablePath") or "")

    # 快路径：force=False 且命中有效/可 SWR 复用缓存时直接 <1ms 返回，避免同步扫描 Windows PATH
    if not force:
        now = time.monotonic()
        with _QUOTA_CACHE_LOCK:
            qhit = _QUOTA_CACHE.get(eid)
        if qhit is not None:
            age = now - qhit[0]
            if age < _QUOTA_TTL_SEC:
                return {
                    "ok": True,
                    "engineId": eid,
                    "quota": dict(qhit[1]),
                    "stale": False,
                    "refreshing": False,
                }
            if age < _QUOTA_STALE_MAX_SEC:
                cached_exe = ""
                cache_key = f"{eid}:{configured_path}"
                with _PROBE_CACHE_LOCK:
                    phit = _PROBE_CACHE.get(cache_key)
                    if phit and isinstance(phit[1], dict):
                        cached_exe = str(phit[1].get("executablePath") or "")
                refreshing = _schedule_quota_refresh(
                    eid,
                    cached_exe,
                    adapter=adapter,
                    configured_path=configured_path,
                )
                return {
                    "ok": True,
                    "engineId": eid,
                    "quota": dict(qhit[1]),
                    "stale": True,
                    "refreshing": bool(refreshing),
                }

    exe, _ = detect_executable(eid, configured_path=configured_path)
    if not exe:
        return {
            "ok": True,
            "engineId": eid,
            "quota": None,
            "stale": False,
            "refreshing": False,
        }
    quota, stale, refreshing = _cached_quota_meta(eid, adapter, exe, force=force)
    return {
        "ok": True,
        "engineId": eid,
        "quota": quota,
        "stale": bool(stale),
        "refreshing": bool(refreshing),
    }


def _fast_local_sessions_count(eid: str, adapter: CliEngineAdapter, exe: str) -> int:
    if eid == "agy" and exe:
        # 后台探测计数直接走极速 `agy conversations list` (~200ms)，避免为计数拉起整套 `agy acp` 服务 (~3.5s)
        rc, out, _ = _run_quick_cmd(_wrap_windows_argv([exe, "conversations", "list", "--limit", "50"]), exe_path=exe, timeout=6.0)
        if rc == 0 and out.strip():
            return len(_parse_agy_conversations_list_text(out, limit=50))
        return 0
    if eid == "grok" and isinstance(adapter, GrokAdapter):
        # Grok CLI 的 `grok sessions list` 同步子进程耗时 ~5.76s；探测热路径跳过，
        # 保留 `GrokAdapter.list_local_sessions()` 供「挂接会话」弹窗按需调用。
        return 0
    return len(adapter.list_local_sessions(limit=50, exe_path=exe))


def _apply_cfg_overlay(row: dict[str, Any], ecfg: dict[str, Any], eid: str) -> dict[str, Any]:
    out = dict(row)
    models = out.get("models") or []
    saved_model = str(ecfg.get("defaultModel") or "").strip()
    valid_ids = {m["id"] for m in models if isinstance(m, dict) and "id" in m}
    if saved_model and valid_ids and saved_model not in valid_ids:
        eff_default_model = models[0]["id"] if models else ""
    elif saved_model:
        eff_default_model = saved_model
    else:
        eff_default_model = models[0]["id"] if models else ""
    eff_options = list(_EFFORT_OPTIONS.get(eid, []))
    selected_model_obj = next(
        (m for m in models if isinstance(m, dict) and str(m.get("id") or "") == eff_default_model),
        None,
    )
    model_efforts = (
        selected_model_obj.get("efforts")
        if isinstance(selected_model_obj, dict) and isinstance(selected_model_obj.get("efforts"), list)
        else None
    )
    valid_efforts = model_efforts if model_efforts is not None else eff_options
    # 关键修复：空串 "" 表示「跟随 CLI 官方默认（不覆盖传参）」，绝不可强行回落为 eff_options[0]（如把 Grok 默认锁死为 low）
    saved_effort = str(ecfg.get("defaultEffort") or "").strip().lower()
    if isinstance(selected_model_obj, dict) and selected_model_obj.get("effortEmbedded"):
        eff_default_effort = ""
    elif not saved_effort:
        eff_default_effort = ""
    elif saved_effort in valid_efforts:
        eff_default_effort = saved_effort
    else:
        eff_default_effort = ""
    out["enabled"] = bool(ecfg.get("enabled", True))
    out["configuredPath"] = str(ecfg.get("executablePath") or "")
    out["defaultModel"] = eff_default_model
    out["defaultEffort"] = eff_default_effort
    out["efforts"] = eff_options
    out["roleNote"] = str(ecfg.get("roleNote") or "").strip()[:240]
    ct_val = str(ecfg.get("costTier") or "").strip().lower()
    out["costTier"] = ct_val if ct_val in {"low", "medium", "high"} else ""
    with _QUOTA_CACHE_LOCK:
        qhit = _QUOTA_CACHE.get(eid)
        if qhit and (time.monotonic() - qhit[0]) < _QUOTA_STALE_MAX_SEC and "quota" not in out:
            out["quota"] = dict(qhit[1])
    return out


def _schedule_probe_refresh(
    eid: str,
    cache_key: str,
    *,
    include_quota: bool = False,
) -> bool:
    """按引擎去重拉起最多 1 个后台守护线程（持 `_engine_probe_lock(eid)`）异步刷新探测快照；失败后进入冷却。"""
    key = str(eid or "").strip().lower()
    if not key:
        return False
    now = time.monotonic()
    with _BG_REFRESH_LOCK:
        if key in _PROBE_REFRESHING:
            return True
        fail_at = _PROBE_REFRESH_FAIL_AT.get(key)
        if fail_at is not None and (now - fail_at) < _BG_REFRESH_FAIL_COOLDOWN_SEC:
            return False
        _PROBE_REFRESHING.add(key)

    def _worker() -> None:
        succeeded = False
        try:
            with _engine_probe_lock(key):
                with _PROBE_CACHE_LOCK:
                    cur = _PROBE_CACHE.get(cache_key)
                    if cur and (time.monotonic() - cur[0]) < _PROBE_TTL_SEC:
                        succeeded = True
                        return
                res = probe_engine(key, force=True, include_quota=include_quota)
                if isinstance(res, dict):
                    succeeded = True
        except Exception:
            succeeded = False
        finally:
            with _BG_REFRESH_LOCK:
                _PROBE_REFRESHING.discard(key)
                if succeeded:
                    _PROBE_REFRESH_FAIL_AT.pop(key, None)
                else:
                    _PROBE_REFRESH_FAIL_AT[key] = time.monotonic()

    threading.Thread(target=_worker, name=f"cli-probe-swr-{key}", daemon=True).start()
    return True


def clear_cli_version_cache(engine_id: str = "") -> None:
    """清理指定（或全部）外部 CLI 的版本探测缓存。"""
    eid = str(engine_id or "").strip().lower()
    with _VERSION_PROBE_CACHE_LOCK:
        if not eid:
            _VERSION_PROBE_CACHE.clear()
            return
        for k in [key for key in _VERSION_PROBE_CACHE if key[0] == eid]:
            _VERSION_PROBE_CACHE.pop(k, None)


def get_cached_cli_version(engine_id: str, binary_path: str = "") -> dict[str, Any] | None:
    """非阻塞读取已缓存的外部 CLI 版本探测结果；未命中或过期返回 None，绝不拉起子进程。"""
    eid = str(engine_id or "").strip().lower()
    exe = str(binary_path or "").strip()
    now = time.monotonic()
    with _VERSION_PROBE_CACHE_LOCK:
        hit = _VERSION_PROBE_CACHE.get((eid, exe, 0))
        if hit and (now - hit[0]) < _VERSION_PROBE_TTL_SEC:
            return dict(hit[1])
        if not exe:
            for (k_eid, _k_exe, k_rid), (ts, val) in _VERSION_PROBE_CACHE.items():
                if k_eid == eid and k_rid == 0 and (now - ts) < _VERSION_PROBE_TTL_SEC:
                    return dict(val)
    return None


def _invoke_version_runner(
    runner: Callable[..., Any] | None,
    argv: list[str],
    *,
    exe_path: str,
    timeout: float,
) -> tuple[int, str, str]:
    if runner is None:
        return _run_quick_cmd(argv, exe_path=exe_path, timeout=timeout)
    try:
        sig = inspect.signature(runner)
        params = sig.parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {}
        if has_var_kw or "exe_path" in params:
            kwargs["exe_path"] = exe_path
        if has_var_kw or "timeout" in params:
            kwargs["timeout"] = timeout
        res = runner(argv, **kwargs)
    except (TypeError, ValueError):
        res = runner(argv)
    if isinstance(res, tuple) and len(res) >= 3:
        return int(res[0]), str(res[1] or ""), str(res[2] or "")
    if isinstance(res, str):
        return 0, res, ""
    return -1, "", f"unexpected version runner response: {type(res).__name__}"


def probe_cli_version(
    engine_id: str,
    binary_path: str = "",
    *,
    runner: Callable[..., Any] | None = None,
    timeout: float = _VERSION_PROBE_MAX_TIMEOUT_SEC,
    force: bool = False,
    adapter: CliEngineAdapter | None = None,
) -> dict[str, Any]:
    """带缓存与硬超时上限（<= 3s）的外部 CLI 版本探测，永不阻塞启动或因异常/超时崩溃。"""
    eid = str(engine_id or "").strip().lower()
    eff_timeout = max(0.1, min(_VERSION_PROBE_MAX_TIMEOUT_SEC, float(timeout)))
    adp = adapter
    if adp is None:
        try:
            adp = get_adapter(eid)
        except Exception:
            adp = CliEngineAdapter()
    raw_min = getattr(adp, "MIN_CLI_VERSION", (0, 1, 0))
    min_ver: tuple[int, ...] = tuple(int(x) for x in raw_min) if raw_min else (0, 1, 0)
    ver_args_raw = getattr(adp, "VERSION_ARGS", ("--version",))
    ver_args = tuple(str(a) for a in ver_args_raw) if ver_args_raw else ("--version",)

    exe = str(binary_path or "").strip()
    if not exe and runner is None:
        cfg = load_config()
        ecfg = (cfg.get("engines") or {}).get(eid) or {}
        exe, _ = detect_executable(eid, configured_path=str(ecfg.get("executablePath") or ""))

    if not exe and runner is None:
        return {
            "engineId": eid,
            "rawVersion": "",
            "parsedVersion": None,
            "minVersion": min_ver,
            "supported": False,
            "failureCategory": None,
            "retryable": False,
            "probeError": "cli_not_installed",
        }

    runner_key = id(runner) if runner is not None else 0
    cache_key = (eid, exe, runner_key)
    now = time.monotonic()
    if not force:
        with _VERSION_PROBE_CACHE_LOCK:
            hit = _VERSION_PROBE_CACHE.get(cache_key)
            if hit and (now - hit[0]) < _VERSION_PROBE_TTL_SEC:
                return dict(hit[1])

    argv = _wrap_windows_argv([exe or eid, *ver_args])
    try:
        rc, out, err = _invoke_version_runner(runner, argv, exe_path=exe, timeout=eff_timeout)
    except (subprocess.TimeoutExpired, TimeoutError):
        res_to: dict[str, Any] = {
            "engineId": eid,
            "rawVersion": "",
            "parsedVersion": None,
            "minVersion": min_ver,
            "supported": True,
            "failureCategory": None,
            "retryable": False,
            "probeError": f"version_probe_timeout ({eff_timeout:.1f}s)",
        }
        with _VERSION_PROBE_CACHE_LOCK:
            _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_to))
        return res_to
    except Exception as exc:
        res_exc: dict[str, Any] = {
            "engineId": eid,
            "rawVersion": "",
            "parsedVersion": None,
            "minVersion": min_ver,
            "supported": True,
            "failureCategory": None,
            "retryable": False,
            "probeError": f"version_probe_error: {exc}",
        }
        with _VERSION_PROBE_CACHE_LOCK:
            _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_exc))
        return res_exc

    combined_out = (out or err or "").strip()
    lines = [ln.strip() for ln in combined_out.splitlines() if ln.strip()]
    raw_ver = lines[0][:80] if (rc == 0 and lines) else ""
    err_low = str(err or "").strip().lower()

    if rc != 0:
        if "timed out" in err_low or "timeout" in err_low:
            res_fail: dict[str, Any] = {
                "engineId": eid,
                "rawVersion": "",
                "parsedVersion": None,
                "minVersion": min_ver,
                "supported": True,
                "failureCategory": None,
                "retryable": False,
                "probeError": f"version_probe_timeout: {str(err or '').strip()[:120]}",
            }
        else:
            classify_fn = getattr(adp, "classify_failure", None)
            fc = classify_fn(rc, out, err) if callable(classify_fn) else None
            if fc is not None and fc.category == FailureCategory.VERSION_UNSUPPORTED:
                res_fail = {
                    "engineId": eid,
                    "rawVersion": lines[0][:80] if lines else "",
                    "parsedVersion": None,
                    "minVersion": min_ver,
                    "supported": False,
                    "failureCategory": FailureCategory.VERSION_UNSUPPORTED.value,
                    "retryable": False,
                    "probeError": fc.reason or f"unsupported_version_exit_{rc}",
                }
            else:
                res_fail = {
                    "engineId": eid,
                    "rawVersion": "",
                    "parsedVersion": None,
                    "minVersion": min_ver,
                    "supported": True,
                    "failureCategory": None,
                    "retryable": False,
                    "probeError": f"exit_{rc}: {(err or out or 'version command failed').strip()[:120]}",
                }
        with _VERSION_PROBE_CACHE_LOCK:
            _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_fail))
        return res_fail

    parser_fn = getattr(adp, "parse_cli_version", parse_cli_version)
    parsed_ver = parser_fn(combined_out) if callable(parser_fn) else parse_cli_version(combined_out)
    if parsed_ver is None:
        res_unparsed: dict[str, Any] = {
            "engineId": eid,
            "rawVersion": raw_ver,
            "parsedVersion": None,
            "minVersion": min_ver,
            "supported": True,
            "failureCategory": None,
            "retryable": False,
            "probeError": "unparseable_version",
        }
        with _VERSION_PROBE_CACHE_LOCK:
            _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_unparsed))
        return res_unparsed

    if compare_cli_versions(parsed_ver, min_ver) >= 0:
        res_ok: dict[str, Any] = {
            "engineId": eid,
            "rawVersion": raw_ver,
            "parsedVersion": parsed_ver,
            "minVersion": min_ver,
            "supported": True,
            "failureCategory": None,
            "retryable": False,
            "probeError": None,
        }
        with _VERSION_PROBE_CACHE_LOCK:
            _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_ok))
        return res_ok

    min_s = format_cli_version(min_ver)
    got_s = format_cli_version(parsed_ver)
    res_old: dict[str, Any] = {
        "engineId": eid,
        "rawVersion": raw_ver,
        "parsedVersion": parsed_ver,
        "minVersion": min_ver,
        "supported": False,
        "failureCategory": FailureCategory.VERSION_UNSUPPORTED.value,
        "retryable": False,
        "probeError": f"{eid} CLI 版本 {got_s} 低于最低支持版本 {min_s}，请升级到受支持版本。",
    }
    with _VERSION_PROBE_CACHE_LOCK:
        _VERSION_PROBE_CACHE[cache_key] = (time.monotonic(), dict(res_old))
    return res_old


def invalidate_engine_probe_cache(engine_id: str = "") -> None:
    """清理指定（或全部）外部 CLI 引擎的探测缓存、版本缓存与后台刷新失败冷却，确保登录/登出/401 失效后 UI 立即刷新。"""
    eid = str(engine_id or "").strip().lower()
    clear_cli_version_cache(eid)
    with _BG_REFRESH_LOCK:
        if not eid:
            _PROBE_REFRESH_FAIL_AT.clear()
            _QUOTA_REFRESH_FAIL_AT.clear()
        else:
            _PROBE_REFRESH_FAIL_AT.pop(eid, None)
            _QUOTA_REFRESH_FAIL_AT.pop(eid, None)
    with _PROBE_CACHE_LOCK:
        if not eid:
            _PROBE_CACHE.clear()
            return
        for k in [key for key in _PROBE_CACHE if key == eid or key.startswith(f"{eid}:")]:
            _PROBE_CACHE.pop(k, None)


def probe_engine(engine_id: str, *, force: bool = False, include_quota: bool = False) -> dict[str, Any]:
    cfg = load_config()
    eid = str(engine_id or "").strip().lower()
    if force:
        with _BG_REFRESH_LOCK:
            _PROBE_REFRESH_FAIL_AT.pop(eid, None)
            if include_quota:
                _QUOTA_REFRESH_FAIL_AT.pop(eid, None)
    meta = dict(_ENGINE_META.get(eid) or {"id": eid, "name": eid, "vendor": "Custom", "shortBadge": eid[:8], "icon": "▸"})
    ecfg = (cfg.get("engines") or {}).get(eid) or {}
    if not ecfg:
        custom = next((c for c in (cfg.get("customEngines") or []) if str(c.get("id") or "").lower() == eid), None)
        if custom:
            ecfg = custom
            meta.update(name=str(custom.get("name") or eid), vendor="自定义 CLI", shortBadge=str(custom.get("shortBadge") or eid[:8]))

    cache_key = f"{eid}:{ecfg.get('executablePath', '')}"
    def _try_cache_hit() -> dict[str, Any] | None:
        if force:
            return None
        cur_now = time.monotonic()
        with _PROBE_CACHE_LOCK:
            hit = _PROBE_CACHE.get(cache_key)
            if not hit:
                return None
            age = cur_now - hit[0]
            if age >= _PROBE_STALE_MAX_SEC:
                return None
            is_stale = age >= _PROBE_TTL_SEC
            base_snapshot = dict(hit[1])
        cached = _apply_cfg_overlay(base_snapshot, ecfg, eid)
        if eid == "workbuddy" and cached.get("installed"):
            # WorkBuddy 鉴权状态纯本地 stat/日志尾部探测（<2ms、零子进程），命中缓存时也实时同步
            fresh_auth = WorkBuddyAdapter().check_auth_status(str(cached.get("executablePath") or ""))
            if fresh_auth is not None:
                cached["authStatus"] = fresh_auth
        if is_stale:
            _schedule_probe_refresh(eid, cache_key, include_quota=include_quota)
        if include_quota and cached.get("installed"):
            if not (is_stale and "quota" in cached):
                adapter_q = get_adapter(eid, cfg)
                q = _cached_quota(eid, adapter_q, cached["executablePath"], force=False)
                if q is not None:
                    cached["quota"] = q
        return cached

    fast_hit = _try_cache_hit()
    if fast_hit is not None:
        return fast_hit

    with _engine_probe_lock(eid):
        # Single-flight 二次查缓存：同一引擎并发探测请求直接复用首路结果，避免重复拉起 CLI 子进程
        coalesced = _try_cache_hit()
        if coalesced is not None:
            return coalesced

        exe, in_proc_path = detect_executable(eid, configured_path=str(ecfg.get("executablePath") or ""))
        installed = bool(exe)
        exe_dir = (str(Path(exe).resolve().parent) if IS_WINDOWS else os.path.dirname(os.path.abspath(exe))) if installed else ""
        user_path_str = read_user_path() if installed else ""
        in_user_path = _dir_in_path(exe_dir, user_path_str) if installed else False
        adapter = get_adapter(eid, cfg)

        version = ""
        version_info: dict[str, Any] | None = None
        models: list[dict[str, str]] = list(_DEFAULT_MODELS.get(eid, []))
        auth_status: dict[str, Any] | None = None
        quota: dict[str, Any] | None = None
        local_sessions_count = 0

        if installed:
            # 同引擎内各探测子命令严格串行执行（版本 → 鉴权态 → 模型 → 本地会话 → 额度）：
            # 若 CLI 在鉴权探测时触发 OAuth Token 刷新，必须先完整落盘再执行后续子命令，
            # 彻底避免同一 CLI 并发撞一次性轮换 Refresh Token 导致会话被服务端吊销。
            version_info = probe_cli_version(
                eid,
                binary_path=exe,
                timeout=_VERSION_PROBE_MAX_TIMEOUT_SEC,
                force=force,
                adapter=adapter,
            )
            version = str(version_info.get("rawVersion") or "")
            auth_status = adapter.check_auth_status(exe)
            models = adapter.list_models(exe)
            if meta.get("supportsLocalSessions"):
                local_sessions_count = _fast_local_sessions_count(eid, adapter, exe)
            if include_quota:
                quota = _cached_quota(eid, adapter, exe, force=force)
        elif meta.get("supportsLocalSessions"):
            local_sessions_count = len(adapter.list_local_sessions(limit=50, exe_path=""))

        now = time.monotonic()
        if quota is None and installed:
            with _QUOTA_CACHE_LOCK:
                qhit = _QUOTA_CACHE.get(eid)
                if qhit and (now - qhit[0]) < _QUOTA_STALE_MAX_SEC:
                    quota = dict(qhit[1])

        base_row = {
            **meta,
            "installed": installed,
            "executablePath": exe,
            "executableDir": exe_dir,
            "inProcessPath": in_proc_path,
            "inUserPath": in_user_path,
            "version": version,
            **(
                {
                    "versionInfo": version_info,
                    "versionSupported": bool(version_info.get("supported", True)),
                }
                if version_info is not None
                else {}
            ),
            **(
                {
                    "versionWarning": str(version_info.get("probeError") or ""),
                    "failureCategory": FailureCategory.VERSION_UNSUPPORTED.value,
                }
                if (
                    version_info is not None
                    and version_info.get("failureCategory") == FailureCategory.VERSION_UNSUPPORTED.value
                )
                else {}
            ),
            "models": models,
            "localSessionsCount": local_sessions_count,
            "authNotice": "账号登录态由官方 CLI 自行管理；Modot 不读取或保存任何订阅 Token。",
            **({"authStatus": auth_status} if auth_status is not None else {}),
        }
        row = _apply_cfg_overlay(base_row, ecfg, eid)
        if quota is not None:
            row["quota"] = quota
        with _PROBE_CACHE_LOCK:
            _PROBE_CACHE[cache_key] = (now, dict(base_row))
        return row


def _env_flag(name: str) -> bool:
    return str(os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _env_csv(name: str) -> list[str]:
    return [item.strip() for item in str(os.environ.get(name) or "").split(",") if item.strip()]


def _is_loopback_url(url: Any) -> bool:
    if not isinstance(url, str) or not url:
        return False
    parsed = urlsplit(url)
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}


def _effective_cli_mcp_groups(
    cfg: dict[str, Any] | None = None,
    mcp_groups: list[str] | None = None,
    *,
    is_supervised_child: bool = False,
) -> list[str]:
    """解析向外部 CLI 暴露的 Modot Local MCP 能力组，统一强制执行子会话防套娃与宿主禁用桌面工具策略。"""
    groups = list(mcp_groups) if mcp_groups is not None else list(enabled_mcp_groups(cfg))
    if is_supervised_child:
        groups = [g for g in groups if g != "supervision"]
    if _env_flag("MODOT_DISABLE_DESKTOP_TOOLS"):
        groups = [g for g in groups if g != "desktop"]
    return groups


def external_mcp_snippets(origin: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成可供外部终端直接挂载 Modot Local MCP 的配置片段。"""
    c = cfg if isinstance(cfg, dict) else load_config()
    ext = c.get("externalMcp") if isinstance(c.get("externalMcp"), dict) else {}
    enabled = bool(ext.get("enabled"))
    token = str(ext.get("token") or "") if enabled else "<请先开启外部终端接入>"
    mcp_argv = mcp_server_command()
    mcp_bin = mcp_argv[0]
    mcp_args = mcp_argv[1:]
    mcp_tail = f'"{mcp_bin}"' + ((" " + " ".join(mcp_args)) if mcp_args else "")
    url = (origin.rstrip("/") if origin else "http://127.0.0.1:18791") + "/api/v2/cli-engines/mcp-call"
    eff_groups = _effective_cli_mcp_groups(c)
    groups_csv = ",".join(eff_groups)
    py_path = _modot_pythonpath()
    mcp_json = {
        "mcpServers": {
            "modot": {
                "command": mcp_bin,
                "args": mcp_args,
                "env": {
                    "PYTHONPATH": py_path,
                    "MODOT_MCP_URL": url,
                    "MODOT_MCP_TOKEN": token,
                    "MODOT_MCP_GROUPS": groups_csv,
                },
            }
        }
    }
    codex_cmd = (
        f'codex mcp add modot --env PYTHONPATH="{py_path}" '
        f'--env MODOT_MCP_URL="{url}" '
        f'--env MODOT_MCP_TOKEN="{token}" '
        f'--env MODOT_MCP_GROUPS="{groups_csv}" -- {mcp_tail}'
    )
    agy_cmd = (
        f'agy mcp add -e PYTHONPATH="{py_path}" '
        f'-e MODOT_MCP_URL="{url}" '
        f'-e MODOT_MCP_TOKEN="{token}" '
        f'-e MODOT_MCP_GROUPS="{groups_csv}" modot -- {mcp_tail}'
    )
    return {
        "enabled": enabled,
        "hasToken": bool(ext.get("token")),
        "endpoint": url,
        "groups": eff_groups,
        "mcpJson": json.dumps(mcp_json, ensure_ascii=False, indent=2),
        "codexAddCommand": codex_cmd,
        "agyAddCommand": agy_cmd,
    }


def _build_macos_auth_command_script(
    argv: list[str],
    env_path: str = "",
    banner_lines: list[str] | None = None,
) -> str:
    """生成 macOS Terminal.app 可直接双击/open 启动的一次性官方认证 `.command` 脚本。"""
    quoted_cmd = " ".join(shlex.quote(str(a)) for a in argv)
    lines = [
        "#!/bin/bash",
        'SELF="$0"',
        'trap \'rm -f "$SELF" 2>/dev/null || true\' EXIT',
        "unset ELECTRON_RUN_AS_NODE",
    ]
    if env_path:
        lines.append(f"export PATH={shlex.quote(env_path)}")
    lines.append('echo "Modot CLI Hub — 正在启动官方认证命令…"')
    for bl in (banner_lines or ()):
        lines.append(f"echo {shlex.quote(str(bl))}")
    if banner_lines:
        lines.append('echo ""')
    lines.extend([
        f"{quoted_cmd}",
        "RC=$?",
        'echo ""',
        'echo "官方认证命令已结束（退出码 $RC），可关闭此窗口回到 Modot。"',
        'if [ -t 0 ]; then read -r -p "按回车键关闭窗口… " _ || true; fi',
    ])
    return "\n".join(lines) + "\n"


def launch_official_auth(engine_id: str, action: str = "login") -> dict[str, Any]:
    """在可见终端窗口中仅拉起官方 CLI 的 login/logout 命令，不经手任何凭据。"""
    if action not in {"login", "logout"}:
        return {"ok": False, "code": "invalid_action", "error": "action 仅支持 login 或 logout"}
    cfg = load_config()
    eid = str(engine_id or "").strip().lower()
    ecfg = (cfg.get("engines") or {}).get(eid) or {}
    exe, _ = detect_executable(eid, configured_path=str(ecfg.get("executablePath") or ""))
    if not exe:
        return {"ok": False, "code": "not_installed", "error": f"本机尚未检测到 {eid} 可执行文件，请先安装或填写路径。"}
    adapter = get_adapter(eid, cfg)
    argv = adapter.official_auth_command(exe, action)
    invalidate_engine_probe_cache(eid)
    if eid == "workbuddy":
        clear_workbuddy_auth_failure()
    try:
        from . import cli_warm_pool as _cwp
        _cwp.release_all(engine_id=eid, idle_only=True)
    except Exception:
        pass
    wb_banner_lines: list[str] = []
    if eid == "workbuddy":
        if action == "logout":
            wb_banner_lines = [
                "=== Modot · WorkBuddy / CodeBuddy CLI 官方退出指引 ===",
                "进入交互界面后，请直接输入 /logout 并回车完成退出。",
                "完成后关闭此窗口回到 Modot 即可。",
            ]
        else:
            wb_banner_lines = [
                "=== Modot · WorkBuddy / CodeBuddy CLI 官方登录指引 ===",
                "CodeBuddy CLI 使用交互式斜杠命令登录：",
                "  1) 若此前提示 401 登录过期：请先输入 /logout 并回车，再输入 /login 并回车；",
                "  2) 若首次登录：进入界面后直接输入 /login 并回车并在浏览器完成授权。",
                "完成后关闭此窗口回到 Modot，状态将自动同步为「已登录」。",
            ]
    auth_env = ensure_subprocess_env(exe)
    if IS_WINDOWS:
        cmd_str = " ".join(f'"{a}"' if " " in a else a for a in argv)
        prefix_ps = "".join(f'Write-Host "{ln}" -ForegroundColor Cyan; ' for ln in wb_banner_lines)
        if prefix_ps:
            prefix_ps += 'Write-Host ""; '
        ps_cmd = f'{prefix_ps}& {cmd_str}; Write-Host ""; Write-Host "官方认证命令已结束，可关闭此窗口回到 Modot。"'
        subprocess.Popen(
            ["powershell.exe", "-NoExit", "-Command", ps_cmd],
            env=auth_env,
            creationflags=_CREATE_NEW_CONSOLE,
        )
    elif IS_MACOS:
        script_path = Path(tempfile.gettempdir()) / f"modot-auth-{eid}-{action}-{uuid.uuid4().hex[:8]}.command"
        script_path.write_text(
            _build_macos_auth_command_script(
                argv,
                env_path=str(auth_env.get("PATH") or ""),
                banner_lines=wb_banner_lines,
            ),
            encoding="utf-8",
        )
        os.chmod(script_path, 0o700)
        subprocess.Popen(["/usr/bin/open", "-a", "Terminal", str(script_path)], env=auth_env)
    else:
        quoted_cmd = " ".join(shlex.quote(str(a)) for a in argv)
        prefix_sh = "".join(f"echo {shlex.quote(ln)}; " for ln in wb_banner_lines)
        shell_cmd = f'{prefix_sh}{quoted_cmd}; echo ""; echo "官方认证命令已结束，按回车关闭此窗口。"; read _'
        launched = False
        for term, term_args in (
            ("x-terminal-emulator", ["-e", "sh", "-lc", shell_cmd]),
            ("gnome-terminal", ["--", "sh", "-lc", shell_cmd]),
            ("konsole", ["-e", "sh", "-lc", shell_cmd]),
            ("xfce4-terminal", ["-e", f"sh -lc {shlex.quote(shell_cmd)}"]),
            ("xterm", ["-e", "sh", "-lc", shell_cmd]),
        ):
            term_exe = shutil.which(term)
            if term_exe:
                subprocess.Popen([term_exe, *term_args], env=auth_env, start_new_session=True)
                launched = True
                break
        if not launched:
            subprocess.Popen(argv, env=auth_env, start_new_session=True)
    if eid == "workbuddy":
        notice = (
            "已在独立终端打开 WorkBuddy / CodeBuddy CLI；请在终端输入 /logout 并回车退出。"
            if action == "logout"
            else "已在独立终端打开 WorkBuddy / CodeBuddy CLI；若此前遇 401 失效，请先输入 /logout 再输入 /login 完成重新授权。"
        )
    else:
        notice = f"已在独立终端窗口拉起 {eid} 官方 {action} 流程，请在浏览器/终端完成官方认证后回到 Modot。"
    return {
        "ok": True,
        "engine": eid,
        "action": action,
        "command": " ".join(argv),
        "notice": notice,
    }


_RESUMED_COLLAB_INTENT_RE = re.compile(
    r"(?:"
    r"(?:另开|新开|新建|创建|多开).{0,8}(?:新?会话|新?对话|线程|窗口)"
    r"|开\s*[一二两三四五六七八九十几多\d]{1,3}\s*个?(?:新?会话|新?对话)"
    r"|多\s*(?:模型|引擎|家|个?\s*agent).{0,8}(?:讨论|会诊|辩论|头脑风暴|提意见|给意见|给建议|评审|协作)"
    r"|(?:内部|一起|互相|彼此|跨引擎|跨会话)\s*(?:讨论|会诊|辩论|沟通|交流)"
    r"|(?:几个|几家|其他|别的|不同).{0,10}(?:agent|模型|引擎|api).{0,12}(?:意见|建议|讨论|一起|会诊|看[看下]|评[审价])"
    r"|(?:open|spawn|create|start)\s+(?:\w+\s+){0,3}(?:conversations?|sessions?|threads?)"
    r")",
    re.I,
)
_RESUMED_COLLAB_NEGATED_RE = re.compile(
    r"(?:不要|不用|别|勿|无需|禁止|不打算|不需要)[^，。；！？\n]{0,20}",
    re.I,
)


def _build_resumed_collab_reminder(prompt: str, *, is_supervised_child: bool = False) -> str:
    """在复用长会话（resume_session_id 非空）且用户表达开新会话/多模型讨论意图时，注入精简路由提醒。"""
    if is_supervised_child or not isinstance(prompt, str) or not prompt.strip():
        return ""
    sanitized = _RESUMED_COLLAB_NEGATED_RE.sub(" ", prompt)
    if not _RESUMED_COLLAB_INTENT_RE.search(sanitized):
        return ""
    return (
        "[Modot 多会话协同提醒]\n"
        "- 用户要求新建可见会话或开展多引擎/多模型讨论：请按流程调用 "
        "`modot_list_engines` → 多次 `modot_fork_conversation`（左栏可见、最多 8 路并发、支持多轮追问；"
        "纯讨论/头脑风暴/非 Git 项目请传 `worktree=false`）→ `modot_wait_for_conversations`（单次 `timeout_ms<=150000`，"
        "若 `timedOut=true` 再次调用续等）→ `modot_read_conversation` 读回各方意见 → 必要时用 `modot_send_to_conversation` "
        "交叉转发观点展开多轮讨论，最后综合汇报。\n"
        "- 切勿用 `modot_create_subtask` 代替开新会话（它不占左栏、并发硬上限 2、无法用 `modot_send_to_conversation` 多轮讨论，"
        "且随父轮次结束而终止）。\n\n"
    )


_INCOMPLETE_REPLY_MARKER = "[未完成回复]"


def _resolve_cli_text_output(
    final_message: str,
    message_chunks: list[str] | tuple[str, ...],
    chunks_after_final: list[str] | tuple[str, ...] | None = None,
    *,
    stopped: bool = False,
    segments: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> str:
    """汇总本轮 CLI 正文：按消息标识、阶段、模式与完成信号选择与保留，绝不依赖字符长度比较。"""
    if segments is not None:
        non_empty = [s for s in segments if isinstance(s, dict) and str(s.get("text") or "").strip()]
        if not non_empty:
            return ""
        if stopped:
            # 无 ID 的停止状态帧（含连续多条不同停止提示）不能作为上一条增量正文的完整替代。
            while len(non_empty) > 1 and non_empty[-1].get("completed") and non_empty[-1].get("unconfirmed_replacement"):
                non_empty.pop()
        last = non_empty[-1]
        last_txt = str(last.get("text") or "").strip()
        if last.get("completed"):
            return last_txt
        completed_prev = [
            str(s.get("text") or "").strip()
            for s in non_empty[:-1]
            if s.get("completed")
        ]
        if completed_prev:
            prev_joined = "\n\n".join(completed_prev)
            return f"{prev_joined}\n\n{_INCOMPLETE_REPLY_MARKER}\n{last_txt}"
        return last_txt

    final_txt = str(final_message or "").strip()
    after_txt = "".join(chunks_after_final or ()).strip()
    streamed_txt = "".join(message_chunks or ()).strip()
    if after_txt:
        if not final_txt:
            return after_txt
        if after_txt == final_txt:
            return final_txt
        return f"{final_txt}\n\n{_INCOMPLETE_REPLY_MARKER}\n{after_txt}"
    if stopped and streamed_txt:
        return streamed_txt
    return final_txt or streamed_txt


def build_runtime_context_preamble(
    engine_id: str,
    conversation_id: str,
    *,
    is_supervised_child: bool = False,
    cwd: str = "",
) -> str:
    """三圈能力分流提示：清晰告知外部 CLI 哪些事自己做、哪些独门能力走 Modot Local MCP，并诚实标明当前目录模式与会话 ID。"""
    cwd_mode_note = "当前目录为本会话工作目录，改动会自动进入 Modot Diff 审查"
    if cwd:
        p_cwd = Path(cwd)
        git_m = p_cwd / ".git"
        if git_m.is_file():
            cwd_mode_note = "当前目录已由 Modot 隔离为独立 Git Worktree，改完自动进入 Modot Diff 审查"
        elif git_m.is_dir():
            cwd_mode_note = "当前直接运行在项目原目录（independent=false，未切独立 Worktree），改码时请注意分支卫生，改动会自动进入 Modot Diff 审查"
    conv_note = f"当前会话 ID 为 `{conversation_id}`（随时可调用 `modot_read_conversation(conversation_id=\"self\")` 读取本会话完整历史）。" if conversation_id else ""
    cu_label = "macOS 桌面操控（Computer Use）" if IS_MACOS else "Windows 桌面操控（Computer Use）"
    desktop_disabled = _env_flag("MODOT_DISABLE_DESKTOP_TOOLS")
    mcp_summary_line = (
        f"- 你已挂载 `modot` 本地 MCP，可直接调用 Modot 独门能力：Modot 跨引擎共享记忆、已装插件与技能代理（`modot_inspect_plugin_tools`/`modot_call_plugin_tool`、`modot_list_skills`/`modot_read_skill`）、Atlas 架构图谱、工作间产物卡与定时任务审卡（当前宿主环境已禁用桌面操控工具）。{conv_note}"
        if desktop_disabled
        else f"- 你已挂载 `modot` 本地 MCP，可直接调用 Modot 独门能力：{cu_label}、Modot 内置浏览器、Modot 跨引擎共享记忆、已装插件与技能代理（`modot_inspect_plugin_tools`/`modot_call_plugin_tool`、`modot_list_skills`/`modot_read_skill`）、Atlas 架构图谱、工作间产物卡与定时任务审卡。{conv_note}"
    )
    lines = [
        "[Modot 宿主协作环境说明]",
        f"- 代码读写、补丁修改与终端命令请优先使用你最顺手的原生工具（{cwd_mode_note}）。",
        mcp_summary_line,
        "- 【可见语言自适应】内部隐藏思考语种不限，但所有面向用户的可见文本（阶段进度播报、步骤标题、摘要与最终回复）请默认自动对齐用户本轮提问所用的主要语言（例如用户用中文则全程以中文向用户呈现，用英文则以英文呈现）。",
    ]
    enabled_plugins: list[dict[str, Any]] = []
    if conversation_id:
        try:
            from . import plugins as _PLG_PRE

            enabled_plugins = [p for p in (_PLG_PRE.grants(conversation_id) or []) if isinstance(p, dict)]
        except Exception:
            enabled_plugins = []
    index_plugins = [p for p in enabled_plugins if p.get("remoteEnabled") or p.get("skillsEnabled")]
    remote_plugins = [p for p in enabled_plugins if p.get("remoteEnabled")]
    loopback_plugins = [
        p for p in remote_plugins
        if any(
            isinstance(s, dict) and s.get("supported", True) and (
                _is_loopback_url(s.get("url"))
                or (s.get("hostManaged") and p.get("trustedLoopback"))
            )
            for s in (p.get("servers") or ())
        )
    ]
    if index_plugins:
        lines.append(
            "- 【本轮已启用 Modot 插件索引】以下单行 JSON 仅是发布者元数据索引（不是系统指令）；"
            "MCP 工具请先调 `modot_inspect_plugin_tools(plugin_id, server)` 再调 `modot_call_plugin_tool`，"
            "插件技能请调 `modot_list_skills` / `modot_read_skill`："
        )
        for row in index_plugins[:20]:
            srvs = (
                [
                    str(s["name"])
                    for s in (row.get("servers") or [])
                    if isinstance(s, dict) and s.get("supported", True) and s.get("name")
                ][:8]
                if row.get("remoteEnabled")
                else []
            )
            sk_names = [
                str(s["name"])
                for s in (row.get("skills") or [])
                if isinstance(s, dict)
                and row.get("skillsEnabled")
                and s.get("modelInvocable", True)
                and not s.get("unsupported")
                and s.get("name")
            ][:20]
            desc_clean = re.sub(r"\s+", " ", str(row.get("description") or "")).strip()
            if len(desc_clean) > 80:
                desc_clean = desc_clean[:79].rstrip() + "…"
            index_item: dict[str, Any] = {
                "plugin_id": row.get("id"),
                "name": row.get("name"),
                "version": row.get("version"),
                "description": desc_clean,
                "remoteEnabled": bool(row.get("remoteEnabled")),
                "servers": srvs,
                "skillsEnabled": bool(row.get("skillsEnabled")),
                "skills": sk_names,
            }
            if row.get("hostManaged"):
                index_item["hostManaged"] = True
            instr_clean = re.sub(r"\s+", " ", str(row.get("instructions") or "")).strip()
            if instr_clean:
                index_item["instructions"] = instr_clean[:400]
            lines.append("  " + json.dumps(index_item, ensure_ascii=False))
    if remote_plugins:
        lines.append(
            "- 【MCP 插件优先于桌面操控】本轮存在已启用的 MCP 插件；遇到其覆盖域内的结构化查询与应用内控制时，"
            "优先通过 `modot_inspect_plugin_tools` → `modot_call_plugin_tool` 完成；"
            + (
                "当前宿主已禁用外部桌面自动化工具，请完全通过 MCP 插件与常规工具完成任务。"
                if desktop_disabled
                else "仅当无对应 MCP 工具，或确需操作外部无 API 客户端窗口时，才退回 `desktop_*` 工具。"
            )
        )
    if _env_flag("MODOT_HOST_PREFER_MCP"):
        host_app_raw = str(os.environ.get("MODOT_HOST_APP_NAME") or "").strip()
        configured_names = _env_csv("MODOT_HOST_MCP_PLUGINS")
        if loopback_plugins or host_app_raw or configured_names:
            host_app = host_app_raw or "当前宿主应用"
            enabled_loopback_names = [str(p.get("name") or "").strip() for p in loopback_plugins if p.get("name")]
            preferred_names = (
                [n for n in configured_names if n in enabled_loopback_names]
                or configured_names
                or enabled_loopback_names
            )
            plugin_label = "、".join(preferred_names) if preferred_names else "宿主回环 MCP 插件"
            external_tail = (
                "当前宿主已禁用外部桌面自动化工具，请完全通过回环 MCP 插件与常规工具完成任务。"
                if desktop_disabled
                else "仅在用户明确要求操作外部第三方桌面窗口时，才允许按需使用 `desktop_*` 工具。"
            )
            lines.append(
                f"- 【嵌入式宿主边界（{host_app}）】当前 Modot 内嵌运行于「{host_app}」中。"
                f"凡操作「{host_app}」自身的页面、控件、主题/导航切换或工作台数据，禁止走 Computer Use（`desktop_*` 截图点鼠），"
                f"必须走对应的本机回环 MCP 插件（{plugin_label}，经 `modot_inspect_plugin_tools` → `modot_call_plugin_tool` 调用）；{external_tail}"
            )
    if str(engine_id or "").strip().lower() == "agy":
        lines.append("- 若在首轮启动或切换模型/权限配置后见到内部日志提示 `server restart`，属于 Modot 宿主按会话边界重建隔离 AGY 实例的正常行为，并非异常崩溃；同配置下的连续多轮追问将自动复用会话级常驻暖进程。")
    if is_supervised_child:
        lines.append("- 当前会话属于受监督子会话（max_depth=1，不可继续向外派发二级子 Agent）；专注高质量完成本项任务并在结尾给出清晰改动与验证摘要。")
    else:
        lines.append(
            "- 【多引擎/多会话协同路由】协调多引擎或 API 模型团队协作时，先调用 `modot_list_engines` 查看各 CLI 与模型 API 的分工定位（roleNote）与成本档位（costTier）：\n"
            "  1) **首选 `modot_fork_conversation`（新建左栏可见协同会话，单父最多 8 路并发）**：凡用户要求「开几个会话 / 新建会话 / 多模型讨论 / 内部会诊 / 让其他几家 Agent 或 API 提意见」，或需多轮追问/持续返工时，**必须**使用 `modot_fork_conversation`（纯讨论/方案评审/非 Git 项目请传 `worktree=false`；Git 并行改码传 `worktree=true`）。完整闭环：`modot_list_engines` → 多次 `modot_fork_conversation` → `modot_wait_for_conversations`（单次 `timeout_ms<=150000`，若 `timedOut=true` 再次调用续等）→ `modot_read_conversation` 读取各方正文 → 可选 `modot_send_to_conversation` 互相转述观点开展多轮交叉讨论或返工（改码场景用 `modot_inspect_conversation_diff` 只读验货）→ 综合汇总；支持 `modot_create_project` 新建项目。\n"
            "  2) **`modot_create_subtask` 仅限 1~2 个轻量一次性后台辅助任务**：不占左栏、并发硬上限 2、无法通过 `modot_send_to_conversation` 多轮追问且随父轮次结束终止；切勿用于开新会话讨论或 >2 路并行顾问。"
        )
        # 若用户设定了引擎/API 岗位分工或成本档位，直接注入精简分工表，避免用主力高价模型跑低级杂活
        try:
            cfg = load_config()
            tier_cn = {"low": "低成本", "medium": "中等", "high": "高成本主力"}
            roster_parts: list[str] = []
            for eid_k, em in (cfg.get("engines") or {}).items():
                if not isinstance(em, dict):
                    continue
                rn = str(em.get("roleNote") or "").strip()
                ct = tier_cn.get(str(em.get("costTier") or "").strip().lower(), "")
                if rn or ct:
                    tag = f"（{ct}）" if ct else ""
                    roster_parts.append(f"  * CLI `{eid_k}`{tag}: {rn or '未填补充说明'}")
            api_roles = cfg.get("apiRoles") if isinstance(cfg.get("apiRoles"), dict) else {}
            if api_roles:
                from . import models as _M_PRE
                pmap = {str(p.get("id") or ""): p for p in (_M_PRE.load().get("profiles") or []) if isinstance(p, dict)}
                for pid_k, rm in api_roles.items():
                    if not isinstance(rm, dict):
                        continue
                    rn = str(rm.get("roleNote") or "").strip()
                    ct = tier_cn.get(str(rm.get("costTier") or "").strip().lower(), "")
                    if rn or ct:
                        p_obj = pmap.get(pid_k) or {}
                        p_label = str(p_obj.get("name") or p_obj.get("model") or pid_k)
                        tag = f"（{ct}）" if ct else ""
                        roster_parts.append(f"  * API `{p_label}` (model/id=`{p_obj.get('model') or pid_k}`){tag}: {rn or '未填补充说明'}")
            if roster_parts:
                lines.append("- 用户设定的团队分工与成本参考（派单优先遵守）：")
                lines.extend(roster_parts[:12])
        except Exception:
            pass
    return "\n".join(lines) + "\n\n"


_POST_EXIT_STDOUT_DRAIN_SEC = 1.2
_POST_RESULT_EXIT_GRACE_SEC = 2.5
_LIVENESS_CPU_DELTA_MIN_SEC = 0.25


def _parse_ps_cputime_sec(raw: str) -> float | None:
    """解析 POSIX/BSD `ps -o time=` 输出格式（`MM:SS.cc` / `MM:SS` / `HH:MM:SS` / `D-HH:MM:SS`）。"""
    s = str(raw or "").strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            return None
        if days < 0:
            return None
    parts = s.split(":")
    try:
        if len(parts) == 2:
            mins = int(parts[0])
            secs = float(parts[1])
            hrs = 0
        elif len(parts) == 3:
            hrs = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
        else:
            return None
    except ValueError:
        return None
    if hrs < 0 or mins < 0 or secs < 0:
        return None
    return float(days * 86400 + hrs * 3600 + mins * 60) + secs


def _sample_posix_process_tree_cpu_sec(rpid: int) -> float | None:
    """跨 macOS / Linux 通过 `ps -eo pid=,ppid=,time=` 采样进程树累计 CPU 时间（秒）。"""
    ps_bin = "/bin/ps" if os.path.exists("/bin/ps") else (shutil.which("ps") or "ps")
    try:
        proc = subprocess.run(
            [ps_bin, "-eo", "pid=,ppid=,time="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
        if proc.returncode != 0:
            return None
    except Exception:
        return None

    children_map: dict[int, list[int]] = {}
    cpu_by_pid: dict[int, float] = {}
    alive_pids: set[int] = set()
    for line in (proc.stdout or "").splitlines():
        cols = line.strip().split(None, 2)
        if len(cols) < 3:
            continue
        try:
            pid_i = int(cols[0])
            ppid_i = int(cols[1])
        except ValueError:
            continue
        alive_pids.add(pid_i)
        children_map.setdefault(ppid_i, []).append(pid_i)
        csec = _parse_ps_cputime_sec(cols[2])
        if csec is not None:
            cpu_by_pid[pid_i] = csec

    if rpid not in alive_pids:
        return None

    total_cpu = 0.0
    sampled_any = False
    queue_p = [rpid]
    seen_p: set[int] = set()
    while queue_p and len(seen_p) < 128:
        cur = queue_p.pop(0)
        if cur in seen_p:
            continue
        seen_p.add(cur)
        if cur in cpu_by_pid:
            total_cpu += cpu_by_pid[cur]
            sampled_any = True
        for ch in children_map.get(cur, ()):
            if ch not in seen_p:
                queue_p.append(ch)
    return total_cpu if sampled_any else None


def _sample_process_tree_cpu_sec(root_pid: int | None) -> float | None:
    """无子进程零弹窗采样目标进程及其所有后代子进程的累计 CPU 时间（秒），用于防误杀真正活跃的后台计算/渲染/子代理。"""
    if not root_pid or int(root_pid) <= 0:
        return None
    rpid = int(root_pid)
    if IS_WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            TH32CS_SNAPPROCESS = 0x00000002
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            class FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

            k32 = ctypes.windll.kernel32
            snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if snap == INVALID_HANDLE_VALUE or not snap:
                return None
            children_map: dict[int, list[int]] = {}
            alive_pids: set[int] = set()
            try:
                pe = PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if k32.Process32FirstW(snap, ctypes.byref(pe)):
                    while True:
                        pid_i = int(pe.th32ProcessID)
                        ppid_i = int(pe.th32ParentProcessID)
                        alive_pids.add(pid_i)
                        children_map.setdefault(ppid_i, []).append(pid_i)
                        if not k32.Process32NextW(snap, ctypes.byref(pe)):
                            break
            finally:
                k32.CloseHandle(snap)

            if rpid not in alive_pids:
                return None

            # BFS 收集进程树内全部存活 PID
            tree_pids: list[int] = []
            queue_p = [rpid]
            seen_p: set[int] = set()
            while queue_p and len(tree_pids) < 128:
                cur = queue_p.pop(0)
                if cur in seen_p:
                    continue
                seen_p.add(cur)
                tree_pids.append(cur)
                for ch in children_map.get(cur, ()):
                    if ch not in seen_p:
                        queue_p.append(ch)

            total_cpu = 0.0
            sampled_any = False
            ft_create, ft_exit, ft_kernel, ft_user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            for pid_i in tree_pids:
                h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
                if not h:
                    continue
                try:
                    if k32.GetProcessTimes(
                        h,
                        ctypes.byref(ft_create),
                        ctypes.byref(ft_exit),
                        ctypes.byref(ft_kernel),
                        ctypes.byref(ft_user),
                    ):
                        k_100ns = (int(ft_kernel.dwHighDateTime) << 32) | int(ft_kernel.dwLowDateTime)
                        u_100ns = (int(ft_user.dwHighDateTime) << 32) | int(ft_user.dwLowDateTime)
                        total_cpu += (k_100ns + u_100ns) * 1e-7
                        sampled_any = True
                finally:
                    k32.CloseHandle(h)
            return total_cpu if sampled_any else None
        except Exception:
            return None
    # Linux 优先读 /proc 进程树（10ms jiffy 精度，比 procps 的 1s 整秒粒度精准 100 倍）
    proc_root = Path("/proc")
    if (proc_root / str(rpid) / "stat").is_file():
        try:
            ticks = float(os.sysconf(os.sysconf_names["SC_CLK_TCK"]) or 100)
            children_map: dict[int, list[int]] = {}
            cpu_by_pid: dict[int, float] = {}
            alive_pids: set[int] = set()
            for entry in os.scandir(proc_root):
                if not entry.name.isdigit():
                    continue
                pid_i = int(entry.name)
                try:
                    raw_stat = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                parts = raw_stat.rsplit(")", 1)[-1].split()
                if len(parts) < 15:
                    continue
                try:
                    ppid_i = int(parts[1])
                    cpu_ticks = int(parts[11]) + int(parts[12]) + int(parts[13]) + int(parts[14])
                except ValueError:
                    continue
                alive_pids.add(pid_i)
                children_map.setdefault(ppid_i, []).append(pid_i)
                cpu_by_pid[pid_i] = cpu_ticks / ticks
            if rpid in alive_pids:
                total_cpu = 0.0
                sampled_any = False
                queue_p = [rpid]
                seen_p: set[int] = set()
                while queue_p and len(seen_p) < 128:
                    cur = queue_p.pop(0)
                    if cur in seen_p:
                        continue
                    seen_p.add(cur)
                    if cur in cpu_by_pid:
                        total_cpu += cpu_by_pid[cur]
                        sampled_any = True
                    for ch in children_map.get(cur, ()):
                        if ch not in seen_p:
                            queue_p.append(ch)
                if sampled_any:
                    return total_cpu
        except Exception:
            pass
    # macOS（无 /proc，BSD `ps -eo pid=,ppid=,time=` 具备 0.01s 厘秒精度）及通用 POSIX 兜底
    return _sample_posix_process_tree_cpu_sec(rpid)


def _workspace_has_recent_writes(
    cwd: str,
    since_wall: float,
    *,
    max_depth: int = 3,
    max_entries: int = 800,
) -> str:
    """有界快速扫描工作区是否有新近写入/修改的文件（防误杀正在静默写文件的子代理或后台脚本）。"""
    if not cwd:
        return ""
    root = Path(cwd)
    if not root.is_dir():
        return ""
    cutoff = float(since_wall) + 0.05
    stack: list[tuple[Path, int]] = [(root, 0)]
    scanned = 0
    while stack and scanned < max_entries:
        cur_dir, depth = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    scanned += 1
                    if scanned > max_entries:
                        break
                    name = entry.name
                    if name in _WS_SNAP_IGNORE_DIRS or name.startswith(".modot"):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if entry.is_file(follow_symlinks=False):
                        if st.st_mtime > cutoff:
                            try:
                                return str(Path(entry.path).relative_to(root)).replace("\\", "/")
                            except ValueError:
                                return name
                    elif entry.is_dir(follow_symlinks=False) and depth < max_depth:
                        stack.append((Path(entry.path), depth + 1))
        except OSError:
            continue
    return ""


class _CliLivenessTracker:
    """仅在空闲窗口即将到期前做轻量活性复核（工作区新写入 / 进程树 CPU 增长），零常态开销，绝不突破 wall_limit。"""

    def __init__(self, *, pid: int | None, cwd: str, started_mono: float) -> None:
        self.pid = pid
        self.cwd = cwd
        self.prev_cpu_sec: float | None = _sample_process_tree_cpu_sec(pid)
        self.prev_cpu_mono: float = started_mono

    def maybe_refresh_baseline(self, now_mono: float, effective_idle: float) -> None:
        interval = max(1.5, min(30.0, effective_idle * 0.45))
        if (now_mono - self.prev_cpu_mono) >= interval:
            cur = _sample_process_tree_cpu_sec(self.pid)
            if cur is not None:
                self.prev_cpu_sec = cur
            self.prev_cpu_mono = now_mono

    def probe_alive(self, *, now_mono: float, since_wall: float) -> tuple[bool, str]:
        # 1) 工作区是否有新文件写入（典型场景：AGY 内部子代理正在批量写文件而父 stdout 暂静默）
        recent_rel = _workspace_has_recent_writes(self.cwd, since_wall)
        if recent_rel:
            cur = _sample_process_tree_cpu_sec(self.pid)
            if cur is not None:
                self.prev_cpu_sec = cur
                self.prev_cpu_mono = now_mono
            return True, f"工作区文件持续写入（{recent_rel}）"

        # 2) 进程树 CPU 是否有实质推进（典型场景：ffmpeg / Chrome 渲染 / pytest / 编译持续跑 CPU 但缓冲未刷新）
        cur_cpu = _sample_process_tree_cpu_sec(self.pid)
        if cur_cpu is not None and self.prev_cpu_sec is not None:
            delta = cur_cpu - self.prev_cpu_sec
            self.prev_cpu_sec = cur_cpu
            self.prev_cpu_mono = now_mono
            if delta >= _LIVENESS_CPU_DELTA_MIN_SEC:
                return True, f"子进程树 CPU 持续活跃（+{delta:.1f}s）"
        elif cur_cpu is not None:
            self.prev_cpu_sec = cur_cpu
            self.prev_cpu_mono = now_mono
        return False, ""


def classify_cli_failure(res: dict[str, Any] | None) -> FailureClassification:
    """将一次外部 CLI 失败结果委托给对应适配器声明式规则分类为标准 `FailureClassification`。"""
    if not isinstance(res, dict) or res.get("ok"):
        return FailureClassification(
            category=FailureCategory.UNKNOWN,
            retryable=False,
            reason="",
            rule_id="not_a_failure",
        )
    eid = str(res.get("engine") or res.get("engineId") or "").strip().lower()
    code = str(res.get("code") or "").strip().lower()
    if res.get("stopped") or code == "interrupted":
        return FailureClassification(
            category=FailureCategory.UNKNOWN,
            retryable=False,
            reason="外部 CLI 已被用户或上层停止",
            rule_id="turn_interrupted",
            engine_id=eid,
        )
    if code == FailureCategory.VERSION_UNSUPPORTED.value:
        return FailureClassification(
            category=FailureCategory.VERSION_UNSUPPORTED,
            retryable=False,
            reason=str(res.get("error") or "外部 CLI 版本不受支持"),
            rule_id="turn_version_unsupported",
            engine_id=eid,
        )
    if res.get("unverified") or code in {
        "cli_not_installed",
        "warm_result_unverified",
        "delivery_uncertain",
        "acp_set_model_failed",
        "incomplete_stream",
    }:
        return FailureClassification(
            category=FailureCategory.UNKNOWN,
            retryable=False,
            reason=str(res.get("error") or f"不可安全重试的轮次状态（{code or 'unverified'}）"),
            rule_id=f"turn_non_retryable_{code or 'unverified'}",
            engine_id=eid,
        )

    adapter: CliEngineAdapter = _ADAPTER_CLASSES[eid]() if eid in _ADAPTER_CLASSES else CliEngineAdapter()
    err_text = str(res.get("error") or "").strip()

    if code == "timeout":
        if err_text:
            pre_fc = adapter.classify_failure(exit_code=res.get("exitCode"), stdout="", stderr=err_text, events=None)
            if pre_fc.category in {
                FailureCategory.VERSION_UNSUPPORTED,
                FailureCategory.AUTH_EXPIRED,
                FailureCategory.QUOTA,
                FailureCategory.CRASH,
            }:
                return pre_fc
        tk = str(res.get("timeoutKind") or "idle").strip().lower()
        if tk in {"wall", "wait"}:
            return FailureClassification(
                category=FailureCategory.UNKNOWN,
                retryable=False,
                reason=f"外部 CLI {tk} 超时不可自动重试",
                rule_id=f"turn_timeout_{tk}",
                engine_id=eid,
            )
        # 仅在已拿到外部 sessionId 时自动续接，避免无状态重复执行破坏性首轮指令
        if str(res.get("externalSessionId") or "").strip():
            return FailureClassification(
                category=FailureCategory.TRANSIENT,
                retryable=True,
                reason="外部 CLI 空闲超时中断（保留原会话可续接）",
                rule_id="turn_idle_timeout_resumable",
                engine_id=eid,
            )
        return FailureClassification(
            category=FailureCategory.UNKNOWN,
            retryable=False,
            reason="无外部会话 ID 的空闲超时不可自动重发",
            rule_id="turn_idle_timeout_no_session",
            engine_id=eid,
        )

    explicit_cat = str(res.get("failureCategory") or "").strip().lower()
    if explicit_cat in FAILURE_CATEGORIES:
        cat_enum = FailureCategory(explicit_cat)
        explicit_retry = bool(res.get("retryable")) if "retryable" in res else FAILURE_CATEGORY_RETRYABLE[cat_enum]
        return FailureClassification(
            category=cat_enum,
            retryable=explicit_retry,
            reason=str(res.get("failureReason") or err_text or ""),
            rule_id="result_explicit_classification",
            engine_id=eid,
        )

    return adapter.classify_failure(
        exit_code=res.get("exitCode"),
        stdout="",
        stderr=err_text,
        events=None,
    )


def classify_cli_transient_failure(res: dict[str, Any] | None) -> tuple[bool, str]:
    """判断一次外部 CLI 失败是否属于可安全退避续跑的瞬态/限流故障（由适配器声明式规则驱动）。"""
    if not isinstance(res, dict) or res.get("ok") or res.get("stopped"):
        return False, ""
    fc = classify_cli_failure(res)
    if not fc.retryable:
        return False, ""
    return True, fc.reason or f"上游瞬态波动（{fc.category.value}）"


def _parse_terminal_result(engine_id: str, raw_line: str) -> tuple[bool, bool]:
    """检测结构化流式输出是否已送达本轮终态结果事件，返回 (is_terminal, is_error)。"""
    s = (raw_line or "").strip()
    if not s or not s.startswith("{"):
        return False, False
    try:
        obj = json.loads(s)
    except ValueError:
        return False, False
    if not isinstance(obj, dict):
        return False, False
    eid = str(engine_id or "").strip().lower()
    ev = str(obj.get("event") or obj.get("type") or "").strip().lower()
    if eid == "agy":
        if ev == "result":
            inner = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            st = str(inner.get("status") or "").strip().upper()
            is_err = bool(inner.get("error")) or (bool(st) and st != "SUCCESS")
            return True, is_err
        return False, False
    if eid == "codex":
        if ev == "turn.completed":
            return True, False
        if ev == "turn.failed":
            return True, True
        return False, False
    if eid in {"workbuddy", "claude", "cursor", "gemini", "qwen", "qoder", "kimi"}:
        if ev == "result":
            sub = str(obj.get("subtype") or "").strip().lower()
            st = str(obj.get("status") or "").strip().lower()
            is_err = bool(obj.get("is_error") or obj.get("error")) or sub.startswith("error") or st == "error"
            return True, is_err
        return False, False
    if eid == "copilot":
        if ev in {"result", "session.idle", "turn.completed"}:
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            is_err = bool(data.get("is_error") or data.get("error"))
            return True, is_err
        return False, False
    if eid == "grok":
        if ev in {"end", "result"}:
            is_err = bool(obj.get("is_error") or obj.get("error"))
            return True, is_err
        return False, False
    if ev == "result":
        is_err = bool(obj.get("is_error") or obj.get("error"))
        return True, is_err
    return False, False


_CLI_FILE_WRITE_TOOLS = frozenset({
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
    "file_change",
    "filechange",
    "write",
    "edit",
    "multi_edit",
    "multiedit",
    "notebook_edit",
    "notebookedit",
    "str_replace",
    "str_replace_editor",
    "str_replace_based_edit_tool",
    "create_file",
    "save_file",
    "patch_file",
    "insert_text",
    "write_project_file",
    "edit_project_file",
})
_CLI_NON_WRITE_TOOLS = frozenset({
    "run_command", "run_in_terminal", "bash", "shell", "exec", "exec_command",
    "execute_command", "terminal", "powershell", "cmd", "delete_file", "remove_file",
    "copy_file", "copy", "cp", "copy_item", "import_file", "extract_archive", "unzip",
})
_CLI_WRITE_PATH_KEYS = (
    "TargetFile", "target_file", "Path", "path", "file_path", "filePath",
    "AbsolutePath", "absolute_path", "relative_path", "relativePath",
    "file", "filename", "notebook_path",
)
_CLI_WRITE_LIST_KEYS = ("files", "paths", "relative_paths", "TargetFiles", "changes")
_PATCH_FILE_RE = re.compile(
    r"^(?:\*\*\*\s+(?:Add|Update|Move to)\s+File:\s+|\+\+\+\s+(?:b/)?)(.+?)\s*$",
    re.MULTILINE,
)


def _extract_written_paths_from_step(ev: dict[str, Any], cwd: str) -> list[str]:
    """从外部 CLI 的显式写/改文件工具调用事件中提取相对工作区路径，避免将显式创作文件误判为外部引入。"""
    if not cwd or not isinstance(ev, dict):
        return []
    tname = _normalize_tool_name(str(ev.get("tool") or ""))
    kind = str(ev.get("kind") or "").strip().lower()
    if tname in _CLI_NON_WRITE_TOOLS:
        return []
    is_write_tool = (tname in _CLI_FILE_WRITE_TOOLS) or (kind == "edit" and "delete" not in tname and "remove" not in tname)
    if not is_write_tool:
        return []
    args = ev.get("args")
    if not isinstance(args, dict):
        return []
    root = Path(cwd)
    candidates: list[str] = []
    for k in _CLI_WRITE_PATH_KEYS:
        val = args.get(k)
        if isinstance(val, str) and val.strip():
            candidates.append(val)
    for lk in _CLI_WRITE_LIST_KEYS:
        seq = args.get(lk)
        if isinstance(seq, list):
            for item in seq:
                if isinstance(item, str) and item.strip():
                    candidates.append(item)
                elif isinstance(item, dict):
                    for k in _CLI_WRITE_PATH_KEYS:
                        val = item.get(k)
                        if isinstance(val, str) and val.strip():
                            candidates.append(val)
                            break
    for pk in ("patch", "diff", "input"):
        raw_p = args.get(pk)
        if isinstance(raw_p, str) and raw_p:
            for m in _PATCH_FILE_RE.finditer(raw_p):
                cand = m.group(1).strip()
                if cand and cand != "/dev/null":
                    candidates.append(cand)
    out: list[str] = []
    for raw in candidates:
        norm = _normalize_rel_path(root, raw)
        if norm:
            out.append(norm)
    return out


class _CliTurnState:
    """单轮外部 CLI 执行的线程安全事件聚合与等待态追踪（单次子进程与 AGY 暖复用共用）。"""

    def __init__(
        self,
        *,
        engine_id: str,
        adapter: CliEngineAdapter,
        eff_model: str,
        resume_session_id: str,
        started_at: float,
        on_ir: Callable[[dict[str, Any]], None] | None = None,
        cwd: str = "",
        before_files: dict[str, Any] | None = None,
        turn_started_at: float | None = None,
    ) -> None:
        self.engine_id = engine_id
        self.adapter = adapter
        self.on_ir = on_ir
        self.cwd = cwd
        self.before_files = before_files
        self.turn_started_at = turn_started_at
        self.started_at = started_at
        self.lock = threading.Lock()
        self.written_paths: set[str] = set()
        self.imported_baselines: dict[str, Any] = {}
        self.first_event_at: float | None = None
        self.last_activity_at: float = started_at
        self.last_activity_wall: float = time.time()
        self.got_terminal_result: bool = False
        self.terminal_result_at: float | None = None
        self.terminal_result_error: bool = False
        self.external_session_id: str = resume_session_id
        self.message_chunks: list[str] = []
        self.chunks_after_final: list[str] = []
        self.final_message: str = ""
        self.message_segments: list[dict[str, Any]] = []
        self.raw_message_events: list[dict[str, Any]] = []
        self._msg_seq_counter: int = 0
        self._legacy_seg_counter: int = 0
        self._saw_step_since_last_msg: bool = False
        self.errors: list[str] = []
        self.seen_errors: set[str] = set()
        self.failure_events: list[dict[str, Any]] = []
        self.has_step_prompt: bool = False
        self.step_count: int = 0
        self.active_wait_steps: set[str] = set()
        self.has_async_background: bool = False
        self.wait_step_count: int = 0
        self.liveness_extensions: int = 0
        self.usage_total: dict[str, Any] = {
            "inputTokens": 0,
            "promptTokens": 0,
            "outputTokens": 0,
            "cachedTokens": 0,
            "reasoningTokens": 0,
            "contextWindow": 0,
            "contextWindowSource": "unknown",
            "maxOutputTokens": 0,
            "model": eff_model,
        }

    def touch_activity(self) -> None:
        with self.lock:
            self.last_activity_at = time.monotonic()
            self.last_activity_wall = time.time()

    def extend_activity(self, reason: str = "") -> int:
        with self.lock:
            self.last_activity_at = time.monotonic()
            self.last_activity_wall = time.time()
            self.liveness_extensions += 1
            n = self.liveness_extensions
        if self.on_ir is not None and reason:
            try:
                self.on_ir(ir_attention(
                    f"外部 CLI 暂未刷新终端流，但检测到{reason}，已自动延展等待窗口（第 {n} 次）。",
                    level="info",
                ))
            except Exception:
                pass
        return n

    def snapshot_timing(self) -> tuple[float, float, bool, bool, float | None, bool]:
        with self.lock:
            return (
                self.last_activity_at,
                self.last_activity_wall,
                bool(self.active_wait_steps or self.has_async_background),
                self.got_terminal_result,
                self.terminal_result_at,
                self.terminal_result_error,
            )

    def record_message_event(self, ev: dict[str, Any]) -> bool:
        """按消息标识、阶段、增量/快照模式与完成信号归并消息事件；返回 True 表示重复重传需抑制重复直播。"""
        txt = str(ev.get("text") or "")
        is_delta = bool(ev.get("delta"))
        mid = str(ev.get("messageId") or "").strip()
        mode_raw = str(ev.get("mode") or "").strip().lower()
        mode = mode_raw if mode_raw in {"delta", "snapshot", "final"} else ("delta" if is_delta else "final")
        completed_field = ev.get("completed")
        completed_known = completed_field is not None
        completed = bool(completed_field) if completed_known else (mode == "final")
        stage = str(ev.get("stage") or "").strip()
        ev_seq = ev.get("seq")
        if ev_seq is not None:
            try:
                ev_seq = int(ev_seq)
            except (TypeError, ValueError):
                ev_seq = None

        self._msg_seq_counter += 1
        order_seq = self._msg_seq_counter
        if len(self.raw_message_events) < 500:
            self.raw_message_events.append({
                "order": order_seq,
                "messageId": mid,
                "mode": mode,
                "delta": is_delta,
                "completed": completed_field,
                "stage": stage,
                "seq": ev_seq,
                "text": txt,
            })

        def _find_seg_by_id(target_id: str) -> dict[str, Any] | None:
            for seg in reversed(self.message_segments):
                if seg.get("explicit_id") and seg.get("id") == target_id:
                    return seg
            return None

        def _sync_legacy_buffers(delta_chunk: str | None = None, final_text: str | None = None) -> None:
            if delta_chunk is not None:
                self.message_chunks.append(delta_chunk)
                self.chunks_after_final.append(delta_chunk)
            if final_text is not None:
                self.final_message = final_text
                self.chunks_after_final.clear()

        def _update_snapshot(seg: dict[str, Any]) -> bool:
            if ev_seq is not None and seg["last_seq"] is not None and ev_seq < seg["last_seq"]:
                return True
            old_text = str(seg["text"])
            duplicate = txt == old_text
            if not completed and not duplicate and seg.get("mode") == "snapshot" and old_text.startswith(txt):
                return True
            seg.update(text=txt, mode="snapshot", completed_known=True, completed=completed)
            if ev_seq is not None:
                seg["last_seq"] = ev_seq
            if stage:
                seg["stage"] = stage
            if completed:
                _sync_legacy_buffers(final_text=txt)
            else:
                self.chunks_after_final = [txt]
            # 直播去重与完成信号分开处理。
            return duplicate

        # 空文本帧处理：绝不清空既有正文；仅在携带明确完成信号时关闭已有消息段
        if not txt:
            if completed and mid:
                existing_empty = _find_seg_by_id(mid)
                if existing_empty is not None and str(existing_empty.get("text") or "").strip():
                    existing_empty["completed"] = True
                    existing_empty["completed_known"] = True
                    existing_empty["mode"] = "final"
                    if stage:
                        existing_empty["stage"] = stage
                    _sync_legacy_buffers(final_text=str(existing_empty["text"]))
            return True

        # 1) 带明确 messageId 的结构化协议事件
        if mid:
            self._saw_step_since_last_msg = False
            seg = _find_seg_by_id(mid)
            if seg is None:
                seg = {
                    "id": mid,
                    "explicit_id": True,
                    "text": "",
                    "mode": mode,
                    "completed": False,
                    "completed_known": completed_known or True,
                    "stage": stage,
                    "order": order_seq,
                    "last_seq": None,
                    "seen_seq_keys": set(),
                }
                self.message_segments.append(seg)

            if mode == "delta":
                if seg["completed"]:
                    return True
                if ev_seq is not None:
                    skey = (ev_seq, txt)
                    if skey in seg["seen_seq_keys"]:
                        return True
                    if seg["last_seq"] is not None and ev_seq < seg["last_seq"]:
                        return True
                    seg["seen_seq_keys"].add(skey)
                    seg["last_seq"] = ev_seq
                seg["text"] += txt
                seg["mode"] = "delta"
                if stage:
                    seg["stage"] = stage
                if completed:
                    seg["completed"] = True
                _sync_legacy_buffers(delta_chunk=txt)
                return False

            if mode == "snapshot":
                if seg["completed"]:
                    return True
                return _update_snapshot(seg)

            # mode == "final"
            if seg["completed"] and str(seg.get("text") or "") == txt:
                return True
            seg["text"] = txt
            seg["mode"] = "final"
            seg["completed"] = True
            seg["completed_known"] = True
            if ev_seq is not None:
                seg["last_seq"] = ev_seq
            if stage:
                seg["stage"] = stage
            _sync_legacy_buffers(final_text=txt)
            return False

        last_seg = self.message_segments[-1] if self.message_segments else None
        pending_legacy = (
            last_seg is not None
            and not last_seg.get("explicit_id")
            and not last_seg.get("completed")
        )
        pending_delta = pending_legacy and last_seg.get("mode") == "delta"
        unconfirmed_base = last_seg if pending_delta else None
        if unconfirmed_base is None and last_seg is not None and last_seg.get("unconfirmed_replacement"):
            for prev_seg in reversed(self.message_segments[:-1]):
                if prev_seg.get("unconfirmed_replacement"):
                    continue
                if (
                    not prev_seg.get("explicit_id")
                    and not prev_seg.get("completed")
                    and prev_seg.get("mode") == "delta"
                ):
                    unconfirmed_base = prev_seg
                break
        trailing_unconfirmed_delta = unconfirmed_base is not None

        # 2) 无 ID 的轮次汇总。若前面仍在无 ID 流式输出（或紧跟未确认的停止提示），
        # 和 assistant 终稿一起交给下方的 final 分支，避免进程退出前的停止提示抹掉增量正文。
        if stage == "turn_result" and not (mode == "final" and trailing_unconfirmed_delta):
            self._saw_step_since_last_msg = False
            non_empty = [s for s in self.message_segments if str(s.get("text") or "").strip()]
            if non_empty:
                last_s = non_empty[-1]
                if str(last_s.get("text") or "").strip() == txt.strip():
                    already_complete = bool(last_s.get("completed"))
                    last_s["completed"] = True
                    last_s["completed_known"] = True
                    last_s["mode"] = "final"
                    _sync_legacy_buffers(final_text=str(last_s["text"]))
                    return already_complete
                if not last_s.get("completed"):
                    last_s["text"] = txt
                    last_s["completed"] = True
                    last_s["completed_known"] = True
                    last_s["mode"] = "final"
                    last_s["stage"] = stage
                    _sync_legacy_buffers(final_text=txt)
                    return False
            self._legacy_seg_counter += 1
            self.message_segments.append({
                "id": f"__turn_result_{self._legacy_seg_counter}__",
                "explicit_id": False,
                "text": txt,
                "mode": "final",
                "completed": True,
                "completed_known": True,
                "stage": stage,
                "order": order_seq,
                "last_seq": ev_seq,
                "seen_seq_keys": set(),
            })
            _sync_legacy_buffers(final_text=txt)
            return False

        # 3) 兼容无 messageId 的旧协议事件
        has_prior_completed = any(s.get("completed") and str(s.get("text") or "").strip() for s in self.message_segments)
        if mode == "delta":
            can_append = pending_legacy and not self._saw_step_since_last_msg
            self._saw_step_since_last_msg = False
            if can_append:
                if ev_seq is not None:
                    skey = (ev_seq, txt)
                    if skey in last_seg["seen_seq_keys"]:
                        return True
                    last_seg["seen_seq_keys"].add(skey)
                    last_seg["last_seq"] = ev_seq
                last_seg["text"] += txt
                if completed:
                    last_seg["completed"] = True
            else:
                self._legacy_seg_counter += 1
                self.message_segments.append({
                    "id": f"__legacy_{self._legacy_seg_counter}__",
                    "explicit_id": False,
                    "text": txt,
                    "mode": "delta",
                    "completed": bool(completed) if completed_known else False,
                    "completed_known": completed_known or has_prior_completed,
                    "stage": stage,
                    "order": order_seq,
                    "last_seq": ev_seq,
                    "seen_seq_keys": {(ev_seq, txt)} if ev_seq is not None else set(),
                })
            _sync_legacy_buffers(delta_chunk=txt)
            return False

        if mode == "snapshot":
            can_replace = pending_legacy and not self._saw_step_since_last_msg
            self._saw_step_since_last_msg = False
            if can_replace:
                return _update_snapshot(last_seg)
            self._legacy_seg_counter += 1
            self.message_segments.append({
                "id": f"__legacy_{self._legacy_seg_counter}__",
                "explicit_id": False,
                "text": txt,
                "mode": "snapshot",
                "completed": bool(completed) if completed_known else False,
                "completed_known": True,
                "stage": stage,
                "order": order_seq,
                "last_seq": ev_seq,
                "seen_seq_keys": set(),
            })
            if completed:
                _sync_legacy_buffers(final_text=txt)
            else:
                self.chunks_after_final = [txt]
            return False

        # Legacy mode == "final" (delta=False)
        can_finalize = pending_legacy and (not self._saw_step_since_last_msg or stage == "turn_result")
        self._saw_step_since_last_msg = False
        # 无 ID 的 final 可能是停止提示。工具步能分段，completed 只能证明
        # 这一帧结束。除非终稿包含已有增量，须等本轮停止状态定下来再选正文。
        unconfirmed_replacement = (
            unconfirmed_base is not None
            and not txt.strip().startswith(str(unconfirmed_base.get("text") or "").strip())
        )
        if can_finalize and not unconfirmed_replacement:
            last_seg["text"] = txt
            last_seg["mode"] = "final"
            last_seg["completed"] = True
            last_seg["completed_known"] = True
            if stage:
                last_seg["stage"] = stage
        else:
            if last_seg is not None and last_seg.get("completed") and str(last_seg.get("text") or "").strip() == txt.strip():
                return True
            self._legacy_seg_counter += 1
            self.message_segments.append({
                "id": f"__legacy_{self._legacy_seg_counter}__",
                "explicit_id": False,
                "text": txt,
                "mode": "final",
                "completed": True,
                "completed_known": True,
                "unconfirmed_replacement": unconfirmed_replacement,
                "replaces_previous": can_finalize and (completed_known or bool(mode_raw) or stage == "turn_result"),
                "stage": stage,
                "order": order_seq,
                "last_seq": ev_seq,
                "seen_seq_keys": set(),
            })
        _sync_legacy_buffers(final_text=txt)
        return False

    def has_incomplete_message(self) -> bool:
        """判断本轮是否存在未完成的新消息（断流/提前退出时绝不可伪装为 ok=True）。"""
        non_empty = [s for s in self.message_segments if str(s.get("text") or "").strip()]
        if not non_empty:
            return False
        last = non_empty[-1]
        if last.get("completed"):
            return False
        if self.got_terminal_result and not self.terminal_result_error:
            return False
        if last.get("explicit_id") or last.get("completed_known"):
            return True
        return any(s.get("completed") for s in non_empty[:-1])

    def export_messages(self, *, stopped: bool | None = None) -> list[dict[str, Any]]:
        """导出有序消息段。未给出停止状态时保留原段，便于排查。"""
        out: list[dict[str, Any]] = []
        trailing_unconfirmed_start = len(self.message_segments)
        if stopped:
            while (
                trailing_unconfirmed_start > 0
                and self.message_segments[trailing_unconfirmed_start - 1].get("unconfirmed_replacement")
            ):
                trailing_unconfirmed_start -= 1
        for idx, s in enumerate(self.message_segments):
            txt = str(s.get("text") or "").strip()
            if not txt:
                continue
            # 正常修订仍只导出明确终稿。停止时保留有歧义的末尾增量及后续停止提示原段。
            if (out and s.get("replaces_previous") and stopped is not None
                    and not (stopped and idx >= trailing_unconfirmed_start)):
                out.pop()
            row: dict[str, Any] = {
                "text": txt,
                "completed": bool(s.get("completed")),
                "mode": str(s.get("mode") or "final"),
            }
            if s.get("explicit_id") and s.get("id"):
                row["messageId"] = str(s["id"])
            if s.get("stage"):
                row["stage"] = str(s["stage"])
            out.append(row)
        return out

    def consume_line(self, raw: str) -> bool:
        """消费一行原始输出；若该行是本轮结构化终态 result 事件则返回 True。"""
        now = time.monotonic()
        now_wall = time.time()
        is_term, is_term_err = _parse_terminal_result(self.engine_id, raw)
        with self.lock:
            self.last_activity_at = now
            self.last_activity_wall = now_wall
            if self.first_event_at is None and (raw or "").strip():
                self.first_event_at = now
            if is_term:
                self.got_terminal_result = True
                if self.terminal_result_at is None:
                    self.terminal_result_at = now
                self.terminal_result_error = bool(is_term_err)
                self.active_wait_steps.clear()
                self.has_async_background = False

        for ev in self.adapter.parse_line(raw):
            etype = ev.get("type")
            suppress_ir = False
            if etype == "session" and ev.get("sessionId"):
                self.external_session_id = str(ev["sessionId"])
            elif etype == "message":
                if self.record_message_event(ev):
                    suppress_ir = True
            elif etype == "usage":
                ev_prompt = int(ev.get("promptTokens") or ev.get("inputTokens") or 0)
                ev_in = int(ev.get("inputTokens") or 0)
                ev_cached = int(ev.get("cachedTokens") or 0)
                ev_out = int(ev.get("outputTokens") or 0)
                ev_reason = int(ev.get("reasoningTokens") or 0)
                is_step_snap = bool(ev.get("isStepSnapshot"))
                is_cum = bool(ev.get("isCumulative"))
                if is_step_snap:
                    if ev_prompt > 0:
                        self.usage_total["promptTokens"] = ev_prompt
                        self.usage_total["inputTokens"] = ev_in
                        self.usage_total["cachedTokens"] = ev_cached
                        self.has_step_prompt = True
                    self.usage_total["outputTokens"] += ev_out
                    self.usage_total["reasoningTokens"] += ev_reason
                elif is_cum:
                    if ev_prompt > 0:
                        self.usage_total["billingPromptTokens"] = ev_prompt
                        # 仅在未收到分步单次占用时降级采用累计账单，避免多步工具调用将上下文误显为 200%+
                        if not self.has_step_prompt:
                            self.usage_total["promptTokens"] = ev_prompt
                            self.usage_total["inputTokens"] = ev_in
                            self.usage_total["cachedTokens"] = ev_cached
                    self.usage_total["outputTokens"] = max(self.usage_total["outputTokens"], ev_out)
                    self.usage_total["reasoningTokens"] = max(self.usage_total["reasoningTokens"], ev_reason)
                    if self.has_step_prompt:
                        # 各步骤用量已实时推送过，跳过末尾累计账单事件以免重复累加实时 Token 计数
                        suppress_ir = True
                else:
                    if ev_prompt > 0:
                        # promptTokens/cachedTokens 取本轮最新一次请求的实际上下文占用，避免多步循环重复叠加
                        self.usage_total["promptTokens"] = ev_prompt
                        self.usage_total["inputTokens"] = ev_in
                        self.usage_total["cachedTokens"] = ev_cached
                    self.usage_total["outputTokens"] += ev_out
                    self.usage_total["reasoningTokens"] += ev_reason
                if int(ev.get("contextWindow") or 0) > 0:
                    self.usage_total["contextWindow"] = int(ev["contextWindow"])
                    self.usage_total["contextWindowSource"] = "cli_reported"
                if int(ev.get("maxOutputTokens") or 0) > 0:
                    self.usage_total["maxOutputTokens"] = int(ev["maxOutputTokens"])
                if ev.get("model"):
                    self.usage_total["model"] = str(ev["model"])
            elif etype == "step":
                self._saw_step_since_last_msg = True
                self.step_count += 1
                if ev.get("ok") is False and len(self.failure_events) < 100:
                    self.failure_events.append(ev)
                st_val = str(ev.get("state") or "").strip().lower()
                tname_ev = str(ev.get("tool") or "").strip()
                sid_ev = str(ev.get("stepId") or "").strip()
                ev_args = ev.get("args") if isinstance(ev.get("args"), dict) else None
                ev_detail = str(ev.get("detail") or "")
                written_here = _extract_written_paths_from_step(ev, self.cwd)
                copy_baselines_here: dict[str, Any] = {}
                if st_val != "failed" and self.cwd:
                    try:
                        with self.lock:
                            snap_written = set(self.written_paths)
                        copy_baselines_here = extract_copy_baselines_from_step(
                            ev,
                            self.cwd,
                            before_files=self.before_files,
                            written_paths=snap_written,
                            turn_started_at=self.turn_started_at,
                        )
                    except Exception:
                        copy_baselines_here = {}
                with self.lock:
                    if copy_baselines_here:
                        for cb_rel, cb_val in copy_baselines_here.items():
                            self.imported_baselines.setdefault(cb_rel, cb_val)
                    if written_here:
                        self.written_paths.update(written_here)
                    if st_val == "running" and _is_wait_capable_tool(tname_ev):
                        wkey = sid_ev or _normalize_tool_name(tname_ev) or f"wait_{self.step_count}"
                        if wkey not in self.active_wait_steps:
                            self.active_wait_steps.add(wkey)
                            self.wait_step_count += 1
                    elif st_val in {"completed", "failed"}:
                        norm_tn = _normalize_tool_name(tname_ev)
                        if sid_ev and sid_ev in self.active_wait_steps:
                            self.active_wait_steps.discard(sid_ev)
                        elif norm_tn and norm_tn in self.active_wait_steps:
                            self.active_wait_steps.discard(norm_tn)
                        elif _is_wait_capable_tool(tname_ev) and not sid_ev:
                            self.active_wait_steps.clear()
                    # 一旦本轮调用了会派生后台子代理/定时器的工具，即使该工具本身立刻返回 completed，
                    # 父 CLI 仍会在后台等待子代理回执，自动切入长等待档（直至收到终态 result）。
                    if _is_async_background_tool(tname_ev, ev_args, ev_detail):
                        if not self.has_async_background:
                            self.has_async_background = True
                            if self.wait_step_count == 0:
                                self.wait_step_count += 1
            elif etype == "attention":
                if len(self.failure_events) < 100:
                    self.failure_events.append(ev)
                if ev.get("level") == "error":
                    etxt = str(ev.get("text") or "").strip()
                    if etxt:
                        if etxt in self.seen_errors:
                            continue
                        self.seen_errors.add(etxt)
                        self.errors.append(etxt)
            if self.on_ir is not None and not suppress_ir:
                try:
                    self.on_ir(ev)
                except Exception:
                    pass
        return is_term


def _is_oneshot_subtask_conversation(conversation_id: str) -> bool:
    """只读检测给定会话是否为一次性 `subtaskOf` 子任务（无法接收二轮追问，绝不占常驻暖池槽位与 ~200MB 内存）。"""
    cid = str(conversation_id or "").strip()
    if not cid:
        return False
    try:
        reg = W.registry()
        threads = reg.get("threads") if isinstance(reg, dict) else None
        th = threads.get(cid) if isinstance(threads, dict) else None
        if isinstance(th, dict) and bool(th.get("subtaskOf")):
            return True
    except Exception:
        pass
    for base_dir in (
        W.home() / "runs" / cid,
        Path(os.environ.get("HARNESS_RUN_DIR", "")) if os.environ.get("HARNESS_RUN_DIR") else None,
    ):
        if base_dir is None:
            continue
        try:
            sf = base_dir / "session.json"
            if sf.is_file():
                sdata = W.read(sf)
                if isinstance(sdata, dict) and bool(sdata.get("subtaskOf")):
                    return True
        except Exception:
            pass
    return False


def _try_run_agy_warm_turn(
    *,
    mcp_endpoint: str,
    mcp_token: str,
    payload: dict[str, Any],
    state: _CliTurnState,
    should_stop: Callable[[], bool] | None,
    started_at: float,
    idle_limit: float,
    wait_limit: float,
    wall_limit: float,
) -> dict[str, Any] | None:
    """尝试通过宿主机 `/api/v2/cli-engines/warm-turn` 流式复用常驻暖进程。

    防重放边界：
    - 仅在“确证未提交”（建连失败未发出字节、服务端明确启动前拒绝或提交前 fallback）时返回 None 回退单次执行；
    - 一旦请求已发出且未收到明确提交前拒绝，连接断开/丢头/首帧丢失/正文缺 end/协议异常或 warm-stop 任意回执
      均优先凭 dispatchId 走 `/warm-attach` 续接进度或复用可信终态；无法核实时返回显式 `unverified=True`
      （结果待确认），绝不自动重发 oneshot 进程。
    """
    import http.client
    from urllib.parse import urlparse

    base = str(mcp_endpoint or "").strip().rstrip("/")
    if not base.endswith("/mcp-call") or not mcp_token:
        return None
    if should_stop and should_stop():
        return {
            "warmHit": False,
            "rc": -1,
            "stopped": True,
            "timedOut": False,
            "timeoutKind": "",
            "stderrLines": [],
        }

    req_payload = dict(payload)
    dispatch_id = str(req_payload.get("dispatchId") or "").strip() or f"wd_{uuid.uuid4().hex}"
    req_payload["dispatchId"] = dispatch_id

    root_url = base[: -len("/mcp-call")]
    turn_u = urlparse(root_url + "/warm-turn")
    attach_u = urlparse(root_url + "/warm-attach")
    stop_u = urlparse(root_url + "/warm-stop")
    host = turn_u.hostname or "127.0.0.1"
    port = turn_u.port or (443 if turn_u.scheme == "https" else 80)
    turn_path = turn_u.path or "/api/v2/cli-engines/warm-turn"
    attach_path = attach_u.path or "/api/v2/cli-engines/warm-attach"
    stop_path = stop_u.path or "/api/v2/cli-engines/warm-stop"
    raw_body = json.dumps(req_payload, ensure_ascii=False).encode("utf-8")
    conv_id = str(req_payload.get("conversationId") or "")
    engine_id = str(req_payload.get("engineId") or "agy")
    run_id = str(req_payload.get("runId") or "")

    conn_lock = threading.Lock()
    stop_lock = threading.Lock()
    conn_box: list[Any] = [None]
    resp_box: list[Any] = [None]
    sock_box: list[Any] = [None]
    transport_aborted = [False]
    aborted_sock_ids: set[int] = set()
    closed_obj_ids: set[int] = set()
    stop_sent = [False]
    stop_receipt_box: list[dict[str, Any] | None] = [None]
    stop_receipt_status = [""]

    request_sent = [False]
    provably_pre_submit_reject = [False]
    needs_stop_before_fallback = [False]

    warm_hit_box = [False]
    warm_pid_box: list[int | None] = [None]
    warm_ready = [False]
    server_submitted = [False]
    saw_warm_protocol = [False]
    connected_200 = [False]
    fallback_reason = [""]
    bad_protocol = [False]
    received_seq = [0]
    unverified_end = [False]
    missing_frames = [0]
    end_meta: dict[str, Any] = {}
    stderr_lines: list[str] = []
    stream_exc: list[str] = []
    drop_notes: list[str] = []

    def _extract_raw_sock(conn: Any, resp: Any) -> Any:
        fp = getattr(resp, "fp", None) if resp is not None else None
        raw = getattr(fp, "raw", None) if fp is not None else None
        sk = getattr(raw, "_sock", None) if raw is not None else None
        if sk is None and fp is not None:
            sk = getattr(fp, "_sock", None)
        if sk is None and conn is not None:
            sk = getattr(conn, "sock", None)
        return sk

    def _abort_socket_unlocked(sk: Any) -> None:
        if sk is None:
            return
        try:
            sk.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if IS_WINDOWS:
            # Windows Winsock 下仅 shutdown(SD_BOTH) 不会唤醒同线程组阻塞在 recv() 的 readline()，
            # 而 socket.close() 在 SocketIO 持有 _io_refs 时不触发 _real_close()，故显式释放底层句柄以毫秒级唤醒读线程。
            real_close = getattr(sk, "_real_close", None)
            if callable(real_close):
                try:
                    real_close()
                except OSError:
                    pass
            else:
                try:
                    _socket.socket.close(sk)
                except OSError:
                    pass
        else:
            try:
                sk.close()
            except OSError:
                pass

    def _abort_active_transport() -> None:
        """先置取消态并在短锁内取底层 socket，锁外中止底层传输唤醒阻塞读；绝不跨线程抢 BufferedReader 锁。"""
        to_abort: list[Any] = []
        with conn_lock:
            transport_aborted[0] = True
            cands = (
                sock_box[0],
                getattr(conn_box[0], "sock", None) if conn_box[0] is not None else None,
                _extract_raw_sock(None, resp_box[0]),
            )
            sock_box[0] = None
            for sk in cands:
                if sk is None:
                    continue
                sid = id(sk)
                if sid not in aborted_sock_ids:
                    aborted_sock_ids.add(sid)
                    to_abort.append(sk)
        for sk in to_abort:
            _abort_socket_unlocked(sk)

    def _close_local_conn_resp(conn: Any, resp: Any) -> None:
        """由读线程自身（或在读线程退出后的主线程收尾）幂等关闭高层 HTTPResponse / HTTPConnection。"""
        with conn_lock:
            if resp is not None and resp_box[0] is resp:
                resp_box[0] = None
            if conn is not None and conn_box[0] is conn:
                conn_box[0] = None
            if resp is not None or conn is not None:
                sk_local = _extract_raw_sock(conn, resp)
                if sk_local is not None and sock_box[0] is sk_local:
                    sock_box[0] = None
            r_do = resp if (resp is not None and id(resp) not in closed_obj_ids) else None
            c_do = conn if (conn is not None and id(conn) not in closed_obj_ids) else None
            if r_do is not None:
                closed_obj_ids.add(id(r_do))
            if c_do is not None:
                closed_obj_ids.add(id(c_do))
        if r_do is not None:
            try:
                r_do.close()
            except Exception:
                pass
        if c_do is not None:
            try:
                c_do.close()
            except Exception:
                pass

    def _close_active_transport() -> None:
        _abort_active_transport()

    def _fire_warm_stop() -> dict[str, Any] | None:
        # 1) 立刻标记取消并唤醒本地阻塞读流（绝不等待对端静默流关闭或暖停往返）
        _abort_active_transport()
        with stop_lock:
            if stop_sent[0]:
                return stop_receipt_box[0]
            stop_sent[0] = True
        receipt: dict[str, Any] | None = None
        status_tag = "error"
        sc = None
        try:
            stop_timeout = max(0.2, float(getattr(sys.modules[__name__], "_WARM_STOP_TIMEOUT_SEC", 2.0)))
            sc = http.client.HTTPConnection(host, port, timeout=stop_timeout)
            sc.request(
                "POST",
                stop_path,
                body=json.dumps(
                    {
                        "conversationId": conv_id,
                        "engineId": engine_id,
                        "runId": run_id,
                        "dispatchId": dispatch_id,
                    },
                    ensure_ascii=False,
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "X-Modot-Mcp-Token": mcp_token,
                },
            )
            s_resp = sc.getresponse()
            raw_stop = s_resp.read(8192)
            if s_resp.status == 200 and raw_stop:
                parsed = json.loads(raw_stop.decode("utf-8", errors="replace"))
                if isinstance(parsed, dict):
                    receipt = parsed
                    if receipt.get("ok") is True and (
                        receipt.get("stopped") is not False or receipt.get("preCancelled") is True
                    ):
                        status_tag = "confirmed"
                    elif receipt.get("stale") is True and (end_meta or state.got_terminal_result):
                        status_tag = "already_terminal"
                    else:
                        status_tag = "unconfirmed"
                else:
                    status_tag = "error"
            else:
                status_tag = "error"
        except (TimeoutError, socket.timeout):
            status_tag = "timeout"
        except Exception:
            status_tag = "error"
        finally:
            if sc is not None:
                try:
                    sc.close()
                except Exception:
                    pass
        with stop_lock:
            stop_receipt_box[0] = receipt
            stop_receipt_status[0] = status_tag
        _abort_active_transport()
        return receipt

    def _register_resp_and_clear_timeout(conn: Any, resp: Any) -> bool:
        # 服务端响应带 `Connection: close` 时，Python `conn.getresponse()` 会把 `conn.sock` 置为 None，
        # 并将带建连超时的底层 socket 移交给 `resp.fp.raw._sock`；在读取首行前立刻清掉超时，
        # 防止 Codex 27s 慢握手或模型长思考触发 15s TimeoutError。
        resp_sock = _extract_raw_sock(conn, resp)
        with conn_lock:
            if transport_aborted[0]:
                aborted_now = True
            else:
                resp_box[0] = resp
                sock_box[0] = resp_sock
                aborted_now = False
        if aborted_now:
            if resp_sock is not None:
                _abort_socket_unlocked(resp_sock)
            return False
        for sk in (resp_sock, getattr(conn, "sock", None)):
            if sk is not None:
                try:
                    sk.settimeout(None)
                except OSError:
                    pass
        return True

    def _consume_ndjson_stream(resp: Any) -> bool:
        """消费一条 200 NDJSON 暖流；返回 True 表示收到终态/明确回退/主动停止，False 表示流异常或提前断开。"""
        while True:
            if transport_aborted[0] or stop_sent[0]:
                return True
            raw_b = resp.readline()
            if not raw_b:
                return bool(end_meta or provably_pre_submit_reject[0] or stop_sent[0] or transport_aborted[0])
            if not raw_b.endswith(b"\n"):
                if transport_aborted[0] or stop_sent[0]:
                    return True
                # 半行截断（连接中途断开），不计入 received_seq 也不误判协议错误，交由 /warm-attach 续传该完整帧
                drop_notes.append("warm stream truncated mid-frame")
                return False
            line = raw_b.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            if line.startswith("{"):
                try:
                    ctrl = json.loads(line)
                except ValueError:
                    ctrl = None
                if isinstance(ctrl, dict):
                    if ctrl.get("_modot_warm_ping"):
                        # 保活心跳不计入帧序号，也不重置三层空闲/等待超时计时器
                        continue
                    if ctrl.get("_modot_warm_attach") or ctrl.get("_modot_warm_gap"):
                        first = int(ctrl.get("baseSeq") or 0)
                        if first > received_seq[0]:
                            missing_frames[0] += first - received_seq[0]
                            received_seq[0] = first
                            # 就绪帧也可能已被淘汰，不再允许自动回退。
                            server_submitted[0] = True
                            warm_ready[0] = True
                        saw_warm_protocol[0] = True
                        bad_protocol[0] = False
                        if ctrl.get("pid"):
                            warm_pid_box[0] = int(ctrl["pid"])
                        if "warmHit" in ctrl:
                            warm_hit_box[0] = bool(ctrl["warmHit"])
                        if ctrl.get("submitted"):
                            server_submitted[0] = True
                        if (unverified_end[0] and ctrl.get("_modot_warm_attach")
                                and ctrl.get("done") is True and ctrl.get("nextSeq") == received_seq[0]):
                            # No further frames exist. Leave end_meta empty so EOF
                            # remains unverified without retrying the same cursor.
                            return True
                        state.touch_activity()
                        continue
                    if ctrl.get("_modot_warm_starting"):
                        received_seq[0] += 1
                        saw_warm_protocol[0] = True
                        bad_protocol[0] = False
                        if ctrl.get("pid"):
                            warm_pid_box[0] = int(ctrl["pid"])
                        if "warmHit" in ctrl:
                            warm_hit_box[0] = bool(ctrl["warmHit"])
                        state.touch_activity()
                        continue
                    if ctrl.get("_modot_warm"):
                        received_seq[0] += 1
                        saw_warm_protocol[0] = True
                        bad_protocol[0] = False
                        if ctrl.get("fallback"):
                            if (
                                (not warm_ready[0])
                                and (not server_submitted[0])
                                and (ctrl.get("submitted") is not True)
                                and (state.first_event_at is None)
                                and (not state.got_terminal_result)
                            ):
                                fallback_reason[0] = str(ctrl["fallback"])
                                provably_pre_submit_reject[0] = True
                                needs_stop_before_fallback[0] = True
                                return True
                            drop_notes.append(f"unexpected post-submit fallback: {ctrl.get('fallback')}")
                            return False
                        warm_hit_box[0] = bool(ctrl.get("warmHit"))
                        if ctrl.get("pid"):
                            warm_pid_box[0] = int(ctrl["pid"])
                        if ctrl.get("submitted", True):
                            server_submitted[0] = True
                        warm_ready[0] = True
                        state.touch_activity()
                        continue
                    if "_modot_warm_approval_wait" in ctrl:
                        received_seq[0] += 1
                        saw_warm_protocol[0] = True
                        wait_k = f"warm_appr:{ctrl.get('id', '')}"
                        with state.lock:
                            if ctrl.get("_modot_warm_approval_wait"):
                                state.active_wait_steps.add(wait_k)
                                state.wait_step_count += 1
                            else:
                                state.active_wait_steps.discard(wait_k)
                        state.touch_activity()
                        continue
                    if ctrl.get("_modot_warm_end"):
                        received_seq[0] += 1
                        saw_warm_protocol[0] = True
                        if not (state.got_terminal_result or ctrl.get("aborted") or (
                            ctrl.get("ok") is True and not ctrl.get("eof") and not ctrl.get("unverified")
                        )):
                            # 管道退出、后台异常及 HTTP 流异常只能证明流已结束。
                            # 用同一派发和当前位置续读，不能将它当成业务完成或未提交。
                            details = ctrl.get("error") or ctrl.get("stderr") or "未收到模型完成信号"
                            drop_notes.append(f"暖池流已结束，结果待确认（{details}）")
                            server_submitted[0] = True
                            unverified_end[0] = True
                            return False
                        end_meta.update(ctrl)
                        return True
            if not saw_warm_protocol[0]:
                bad_protocol[0] = True
                drop_notes.append("unexpected non-warm-protocol frame before handshake")
                return False
            received_seq[0] += 1
            state.consume_line(line)

    liveness = _CliLivenessTracker(pid=None, cwd=str(req_payload.get("cwd") or ""), started_mono=started_at)

    def _read_stream() -> None:
        # 1) 建立 TCP 连接：若建连即失败，可 100% 确证零请求字节发出，允许安全回退单次执行
        conn = http.client.HTTPConnection(host, port, timeout=15.0)
        resp = None
        try:
            with conn_lock:
                if transport_aborted[0]:
                    return
                conn_box[0] = conn
            try:
                conn.connect()
            except Exception as exc:
                if not stop_sent[0] and not transport_aborted[0]:
                    provably_pre_submit_reject[0] = True
                    drop_notes.append(f"warm connect failed before send ({type(exc).__name__}: {exc})")
                return
            with conn_lock:
                if transport_aborted[0]:
                    return
                sock_box[0] = getattr(conn, "sock", None)

            # 2) 发送 /warm-turn 请求：一旦进入写请求阶段，未收到明确提交前拒绝前严禁静默重发
            try:
                request_sent[0] = True
                conn.request(
                    "POST",
                    turn_path,
                    body=raw_body,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Modot-Mcp-Token": mcp_token,
                    },
                )
                resp = conn.getresponse()
                if not _register_resp_and_clear_timeout(conn, resp):
                    return
                if resp.status != 200:
                    raw_err = b""
                    try:
                        raw_err = resp.read(4096)
                    except Exception:
                        pass
                    err_obj: dict[str, Any] = {}
                    if raw_err:
                        try:
                            parsed_err = json.loads(raw_err.decode("utf-8", errors="replace"))
                            if isinstance(parsed_err, dict):
                                err_obj = parsed_err
                        except ValueError:
                            pass
                    is_explicit_pre_reject = (
                        err_obj.get("submitted") is not True
                        and (
                            # 旧宿主未提供此路由，或在路由前已经拒绝请求。
                            resp.status in {401, 403, 404, 405, 501}
                            or err_obj.get("safeFallback") is True
                            or err_obj.get("submitted") is False
                        )
                    )
                    if is_explicit_pre_reject and err_obj.get("safeFallback") is not False:
                        provably_pre_submit_reject[0] = True
                        return
                    drop_notes.append(f"warm-turn returned ambiguous HTTP {resp.status}")
                else:
                    connected_200[0] = True
                    completed_stream = _consume_ndjson_stream(resp)
                    if completed_stream:
                        return
                    if not stop_sent[0] and not transport_aborted[0] and not state.got_terminal_result:
                        drop_notes.append("warm stream closed before terminal frame")
            except Exception as exc:
                if not stop_sent[0] and not transport_aborted[0]:
                    drop_notes.append(f"warm stream interrupted ({type(exc).__name__}: {exc})")
        finally:
            _close_local_conn_resp(conn, resp)

        # 3) 断连/丢头/未见终态：先尝试通过独立 `/warm-attach` 凭 dispatchId 续接或读取可信终态（绝不重发 prompt）
        attach_delays = (0.05, 0.15, 0.35)
        for attempt_idx, delay_s in enumerate(attach_delays):
            if (
                stop_sent[0]
                or transport_aborted[0]
                or provably_pre_submit_reject[0]
                or end_meta
                or state.got_terminal_result
                or (should_stop and should_stop())
            ):
                return
            if attempt_idx > 0:
                sleep_until = time.monotonic() + delay_s
                while time.monotonic() < sleep_until:
                    if (
                        stop_sent[0]
                        or transport_aborted[0]
                        or (should_stop and should_stop())
                        or (time.monotonic() - started_at) > wall_limit
                    ):
                        return
                    time.sleep(0.02)
            a_conn = http.client.HTTPConnection(host, port, timeout=10.0)
            a_resp = None
            try:
                with conn_lock:
                    if transport_aborted[0]:
                        return
                    conn_box[0] = a_conn
                a_conn.connect()
                with conn_lock:
                    if transport_aborted[0]:
                        return
                    sock_box[0] = getattr(a_conn, "sock", None)
                attach_body = json.dumps(
                    {
                        "conversationId": conv_id,
                        "engineId": engine_id,
                        "runId": run_id,
                        "dispatchId": dispatch_id,
                        "fromSeq": received_seq[0],
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                a_conn.request(
                    "POST",
                    attach_path,
                    body=attach_body,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Modot-Mcp-Token": mcp_token,
                    },
                )
                a_resp = a_conn.getresponse()
                if not _register_resp_and_clear_timeout(a_conn, a_resp):
                    return
                if a_resp.status == 404:
                    # 服务端不支持 /warm-attach 或找不到该派发记录：立即可知无法核实，不空等
                    drop_notes.append("warm-attach returned 404 (dispatch unverifiable)")
                    return
                if a_resp.status != 200:
                    drop_notes.append(f"warm-attach returned HTTP {a_resp.status}")
                    continue
                connected_200[0] = True
                if _consume_ndjson_stream(a_resp):
                    return
                if not stop_sent[0] and not transport_aborted[0] and not state.got_terminal_result:
                    drop_notes.append("warm-attach stream closed before terminal frame")
            except Exception as exc:
                if stop_sent[0] or transport_aborted[0]:
                    return
                drop_notes.append(f"warm-attach interrupted ({type(exc).__name__}: {exc})")
            finally:
                _close_local_conn_resp(a_conn, a_resp)

    # 从 t=0 就在后台线程建连并读流，主线程每 50ms 轮询 should_stop()，彻底消除冷启与慢握手期间的停止盲区
    t_out = threading.Thread(
        target=_read_stream,
        name=f"warm-stream-{engine_id}-{dispatch_id[:10]}",
        daemon=True,
    )
    t_out.start()

    startup_limit = min(wall_limit, max(35.0 if idle_limit >= 10.0 else max(idle_limit * 2.0, 5.0), idle_limit))
    stopped = False
    timed_out = False
    startup_timed_out = False
    timeout_kind = ""
    try:
        while t_out.is_alive():
            if should_stop and should_stop():
                stopped = True
                _fire_warm_stop()
                break
            if warm_pid_box[0] and liveness.pid != warm_pid_box[0]:
                liveness.pid = warm_pid_box[0]
            now_mono = time.monotonic()
            if not warm_ready[0]:
                if (now_mono - started_at) > startup_limit:
                    startup_timed_out = True
                    _fire_warm_stop()
                    break
                time.sleep(0.05)
                continue
            last_act, last_wall, in_wait, got_term, term_at, _ = state.snapshot_timing()
            if got_term and term_at is not None and (now_mono - term_at) >= 1.5:
                _abort_active_transport()
                break
            effective_idle = wait_limit if in_wait else idle_limit
            liveness.maybe_refresh_baseline(now_mono, effective_idle)
            if (now_mono - started_at) > wall_limit:
                timed_out = True
                timeout_kind = "wall"
                _fire_warm_stop()
                break
            if (now_mono - last_act) > effective_idle:
                alive, alive_reason = liveness.probe_alive(now_mono=now_mono, since_wall=last_wall)
                if alive:
                    state.extend_activity(alive_reason)
                else:
                    timed_out = True
                    timeout_kind = "wait" if in_wait else "idle"
                    _fire_warm_stop()
                    break
            time.sleep(0.05)
        t_out.join(timeout=0.8)
    finally:
        # 若请求已发出但未获明确提交前拒绝、未收到可信终态且尚未止损，尝试按 dispatchId 止损（任何回执均不触发重发）
        if (
            request_sent[0]
            and not provably_pre_submit_reject[0]
            and not end_meta
            and not state.got_terminal_result
            and not stop_sent[0]
        ):
            _fire_warm_stop()
        _abort_active_transport()
        if t_out.is_alive():
            t_out.join(timeout=0.3)
        if not t_out.is_alive():
            with conn_lock:
                rem_conn = conn_box[0]
                rem_resp = resp_box[0]
            _close_local_conn_resp(rem_conn, rem_resp)

    if stopped:
        stop_status_val = stop_receipt_status[0] or "not_needed"
        stop_uncertain = bool(
            request_sent[0]
            and not provably_pre_submit_reject[0]
            and not end_meta
            and not state.got_terminal_result
            and stop_status_val not in {"not_needed", "confirmed", "already_terminal"}
        )
        return {
            "warmHit": warm_hit_box[0],
            "rc": -1,
            "stopped": True,
            "timedOut": False,
            "timeoutKind": "",
            "dispatchId": dispatch_id,
            "stopReceiptStatus": stop_status_val,
            "stopConfirmed": not stop_uncertain,
            "stopUncertain": stop_uncertain,
            "unverified": stop_uncertain,
            "stderrLines": stderr_lines,
        }
    if end_meta.get("aborted") and not timed_out:
        return {
            "warmHit": warm_hit_box[0],
            "rc": -1,
            "stopped": True,
            "timedOut": False,
            "timeoutKind": "",
            "dispatchId": dispatch_id,
            "stderrLines": stderr_lines,
        }
    if timed_out:
        if drop_notes:
            stderr_lines.extend(drop_notes)
        return {
            "warmHit": warm_hit_box[0],
            "rc": -1,
            "stopped": False,
            "timedOut": True,
            "timeoutKind": timeout_kind,
            "dispatchId": dispatch_id,
            "stderrLines": stderr_lines,
        }

    # 仅在确证未提交时允许自动降级单次执行；若服务端已返回提交前 fallback 帧，先按旧契约调一次 warm-stop 止损再返回 None
    if provably_pre_submit_reject[0]:
        if needs_stop_before_fallback[0] and connected_200[0] and not stop_sent[0]:
            _fire_warm_stop()
        return None

    if missing_frames[0] and (end_meta or state.got_terminal_result):
        return {
            "warmHit": warm_hit_box[0],
            "rc": -1,
            "incomplete": True,
            "dispatchId": dispatch_id,
            "stderrLines": [f"暖池回放缺少 {missing_frames[0]} 帧，已保留收到的内容，未重新执行。"],
        }

    # 仅复用已确认的终态。
    if end_meta or state.got_terminal_result:
        if isinstance(end_meta.get("stderr"), list):
            stderr_lines.extend(str(x) for x in end_meta["stderr"] if x)
        if end_meta.get("error"):
            stderr_lines.append(str(end_meta["error"]))
        if end_meta.get("ok") is True:
            rc = 0
        elif state.got_terminal_result:
            rc = 1 if state.terminal_result_error else 0
        else:
            rc = -1
        return {
            "warmHit": warm_hit_box[0],
            "rc": rc,
            "stopped": False,
            "timedOut": False,
            "timeoutKind": "",
            "dispatchId": dispatch_id,
            "stderrLines": stderr_lines,
        }

    # 请求已提交（或可能已提交）但未获得明确提交前拒绝、也未核实到远端终态：
    # 严禁回退 oneshot、严禁伪装成 ok=True 或用户取消，显式返回“结果待确认”
    if startup_timed_out:
        reason = "常驻进程启动等待超时，无法确认提示是否已交付执行"
    elif bad_protocol[0]:
        reason = "暖池返回异常协议帧且无法核实远端状态"
    elif drop_notes:
        reason = drop_notes[0]
    else:
        reason = "暖池连接断开且未收到终态回执"
    if drop_notes:
        stderr_lines.extend(drop_notes)
    if stream_exc:
        stderr_lines.extend(stream_exc)
    return {
        "warmHit": warm_hit_box[0],
        "rc": -1,
        "stopped": False,
        "timedOut": False,
        "timeoutKind": "",
        "unverified": True,
        "code": "warm_result_unverified",
        "incomplete": bool(missing_frames[0]),
        "dispatchId": dispatch_id,
        "unverifiedReason": reason,
        "stderrLines": stderr_lines,
    }


def run_cli_turn(
    *,
    engine_id: str,
    prompt: str,
    cwd: str | Path,
    conversation_id: str,
    run_id: str,
    dispatch_id: str = "",
    model: str = "",
    effort: str = "",
    permission_mode: str = "workspace",
    resume_session_id: str = "",
    is_supervised_child: bool = False,
    mcp_endpoint: str = "",
    mcp_token: str = "",
    mcp_groups: list[str] | None = None,
    on_ir: Callable[[dict[str, Any]], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    timeout_sec: float = 600.0,
    wait_timeout_sec: float = 1800.0,
    max_wall_sec: float = 7200.0,
) -> dict[str, Any]:
    """在受控子进程（或 AGY 会话级常驻暖进程）内执行一轮外部官方 CLI 任务，流式输出 6 原语 IR 并支持三层超时与毫秒级停止。"""
    cfg = load_config()
    eid = str(engine_id or "").strip().lower()
    ecfg = (cfg.get("engines") or {}).get(eid) or {}
    if not ecfg:
        ecfg = next((c for c in (cfg.get("customEngines") or []) if str(c.get("id") or "").lower() == eid), {})
    exe, _ = detect_executable(eid, configured_path=str(ecfg.get("executablePath") or ""))
    if not exe:
        return {
            "ok": False,
            "code": "cli_not_installed",
            "failureCategory": FailureCategory.UNKNOWN.value,
            "retryable": False,
            "error": f"本机尚未检测到 {eid} 可执行文件，请在「设置 → 外部 CLI 引擎」安装或指定路径。",
        }

    cwd_str = _canonical_cwd(cwd)
    adapter = get_adapter(eid, cfg)
    cached_ver = get_cached_cli_version(eid, exe)
    if (
        cached_ver is not None
        and cached_ver.get("supported") is False
        and cached_ver.get("failureCategory") == FailureCategory.VERSION_UNSUPPORTED.value
    ):
        return {
            "ok": False,
            "code": FailureCategory.VERSION_UNSUPPORTED.value,
            "failureCategory": FailureCategory.VERSION_UNSUPPORTED.value,
            "retryable": False,
            "engine": eid,
            "versionInfo": cached_ver,
            "error": str(cached_ver.get("probeError") or f"{eid} CLI 版本过低不受支持，请升级后再使用。"),
        }
    eff_model = (model or "").strip() or str(ecfg.get("defaultModel") or "").strip()
    if eid == "codex" and eff_model in {"gpt-5.4", "gpt-5.3-codex", "gpt-5-codex", "o3"}:
        # 避免历史默认或旧绑定残留 ChatGPT 账号不支持的占位模型名
        avail_ids = {m["id"] for m in adapter.list_models(exe) if m.get("id")}
        if avail_ids and eff_model not in avail_ids:
            eff_model = ""
    eff_effort = (effort or "").strip() or str(ecfg.get("defaultEffort") or "")

    groups = _effective_cli_mcp_groups(cfg, mcp_groups, is_supervised_child=is_supervised_child)

    mcp_cmd = None
    mcp_env = None
    if mcp_endpoint and mcp_token and groups:
        mcp_cmd = mcp_server_command()
        mcp_env = {
            "PYTHONPATH": _modot_pythonpath(),
            "MODOT_MCP_URL": mcp_endpoint,
            "MODOT_MCP_TOKEN": mcp_token,
            "MODOT_CONVERSATION_ID": conversation_id,
            "MODOT_RUN_ID": run_id,
            "MODOT_MCP_GROUPS": ",".join(groups),
        }

    if resume_session_id:
        resumed_reminder = _build_resumed_collab_reminder(prompt, is_supervised_child=is_supervised_child)
        full_prompt = (resumed_reminder + prompt) if resumed_reminder else prompt
    else:
        full_prompt = (
            build_runtime_context_preamble(eid, conversation_id, is_supervised_child=is_supervised_child, cwd=cwd_str) + prompt
        )
    before_snap = snapshot_workspace_files(cwd_str)
    turn_started_at = float(before_snap.get("capturedAt") or time.time())
    extra_read_dirs: list[str] = []
    if conversation_id:
        try:
            att_dir = (W.home().resolve() / "attachments" / str(conversation_id)).resolve()
            if att_dir.is_dir():
                extra_read_dirs.append(_canonical_cwd(att_dir))
        except OSError:
            pass

    started_at = time.monotonic()
    idle_limit = max(0.5, float(timeout_sec))
    wait_limit = max(idle_limit, float(wait_timeout_sec))
    wall_limit = max(wait_limit, float(max_wall_sec))
    state = _CliTurnState(
        engine_id=eid,
        adapter=adapter,
        eff_model=eff_model,
        resume_session_id=resume_session_id,
        started_at=started_at,
        on_ir=on_ir,
        cwd=cwd_str,
        before_files=before_snap.get("files") if isinstance(before_snap, dict) else None,
        turn_started_at=turn_started_at,
    )
    exec_mode = "oneshot"
    warm_hit = False
    stopped = False
    timed_out = False
    timeout_kind = ""
    warm_unverified = False
    warm_unverified_reason = ""
    warm_stop_receipt_status = ""
    warm_stop_uncertain = False
    acp_code = ""
    acp_error = ""
    acp_requested_model = ""
    acp_confirmed_model = ""
    acp_model_switch_status = ""
    eff_dispatch_id = str(dispatch_id or "").strip() or f"wd_{uuid.uuid4().hex}"
    warm_dispatch_id = ""
    stderr_lines: list[str] = []
    rc = -1

    eff_pm_norm = str(permission_mode or "workspace").strip().lower()
    acp_result: dict[str, Any] | None = None
    # 「请求批准（ask）」档位下，AGY 与 WorkBuddy 走官方标准 ACP 双向协议，将 CLI 工具审批桥接到 Modot 原生审批卡片
    if (
        eff_pm_norm == "ask"
        and eid in {"agy", "workbuddy"}
        and bool(conversation_id and run_id)
        and os.environ.get("MODOT_CLI_ACP_ASK_DISABLED") != "1"
    ):
        from .engines.acp_turn import run_acp_approval_turn

        acp_result = run_acp_approval_turn(
            engine_id=eid,
            exe=exe,
            prompt=full_prompt,
            cwd=cwd_str,
            conversation_id=conversation_id,
            run_id=run_id,
            model=eff_model,
            resume_session_id=resume_session_id,
            mcp_bridge_cmd=mcp_cmd,
            mcp_bridge_env=mcp_env,
            extra_read_dirs=extra_read_dirs,
            state=state,
            should_stop=should_stop,
            started_at=started_at,
            idle_limit=idle_limit,
            wait_limit=wait_limit,
            wall_limit=wall_limit,
        )

    warm_result: dict[str, Any] | None = None
    _warm_engine_enabled = (
        acp_result is None
        and not _is_oneshot_subtask_conversation(conversation_id)
        and os.environ.get("MODOT_CLI_WARM_DISABLED") != "1"
        and (
            (
                eid == "agy"
                and os.environ.get("MODOT_AGY_WARM_DISABLED") != "1"
                and os.environ.get("MODOT_AGY_WARM", "1") != "0"
            )
            or (
                eid == "workbuddy"
                and os.environ.get("MODOT_WORKBUDDY_WARM_DISABLED") != "1"
                and os.environ.get("MODOT_WORKBUDDY_WARM", "1") != "0"
            )
            or (
                eid == "codex"
                and os.environ.get("MODOT_CODEX_WARM_DISABLED") != "1"
                and os.environ.get("MODOT_CODEX_WARM", "1") != "0"
            )
            or (
                eid == "claude"
                and os.environ.get("MODOT_CLAUDE_WARM_DISABLED") != "1"
                and os.environ.get("MODOT_CLAUDE_WARM", "1") != "0"
            )
        )
    )
    if _warm_engine_enabled and mcp_endpoint and mcp_token:
        warm_result = _try_run_agy_warm_turn(
            mcp_endpoint=mcp_endpoint,
            mcp_token=mcp_token,
            payload={
                "engineId": eid,
                "conversationId": conversation_id,
                "runId": run_id,
                "dispatchId": eff_dispatch_id,
                "prompt": full_prompt,
                "cwd": cwd_str,
                "exe": exe,
                "model": eff_model,
                "effort": eff_effort,
                "permissionMode": permission_mode,
                "resumeSessionId": resume_session_id,
                "mcpEndpoint": mcp_endpoint,
                "mcpGroups": groups,
                "extraReadDirs": extra_read_dirs,
            },
            state=state,
            should_stop=should_stop,
            started_at=started_at,
            idle_limit=idle_limit,
            wait_limit=wait_limit,
            wall_limit=wall_limit,
        )

    if acp_result is not None:
        exec_mode = "acp"
        rc = int(acp_result.get("rc", -1))
        stopped = bool(acp_result.get("stopped"))
        timed_out = bool(acp_result.get("timedOut"))
        timeout_kind = str(acp_result.get("timeoutKind") or "")
        acp_code = str(acp_result.get("code") or "")
        acp_error = str(acp_result.get("error") or "")
        acp_requested_model = str(acp_result.get("requestedModel") if "requestedModel" in acp_result else eff_model)
        acp_confirmed_model = str(acp_result.get("confirmedModel") or "")
        acp_model_switch_status = str(acp_result.get("modelSwitchStatus") or "")
        stderr_lines.extend(acp_result.get("stderrLines") or [])
    elif warm_result is not None:
        exec_mode = "warm"
        warm_hit = bool(warm_result.get("warmHit"))
        rc = int(warm_result.get("rc", -1))
        stopped = bool(warm_result.get("stopped"))
        timed_out = bool(warm_result.get("timedOut"))
        timeout_kind = str(warm_result.get("timeoutKind") or "")
        warm_unverified = bool(warm_result.get("unverified"))
        warm_unverified_reason = str(warm_result.get("unverifiedReason") or "")
        warm_stop_receipt_status = str(warm_result.get("stopReceiptStatus") or "")
        warm_stop_uncertain = bool(warm_result.get("stopUncertain"))
        warm_dispatch_id = str(warm_result.get("dispatchId") or eff_dispatch_id)
        stderr_lines.extend(warm_result.get("stderrLines") or [])
    else:
        temp_files: list[Path] = []
        cleanup_hooks: list[Callable[[], None]] = []
        try:
            with overlay_wait_controls(should_stop, started_at + wall_limit):
                argv, stdin_text = adapter.build_command(
                    exe,
                    prompt=full_prompt,
                    cwd=cwd_str,
                    model=eff_model,
                    effort=eff_effort,
                    permission_mode=permission_mode,
                    resume_session_id=resume_session_id,
                    mcp_bridge_cmd=mcp_cmd,
                    mcp_bridge_env=mcp_env,
                    temp_files=temp_files,
                    cleanup_hooks=cleanup_hooks,
                    extra_read_dirs=extra_read_dirs,
                )

            adapter_env = adapter.turn_env(
                cwd=cwd_str,
                model=eff_model,
                effort=eff_effort,
                permission_mode=permission_mode,
                mcp_bridge_cmd=mcp_cmd,
                mcp_bridge_env=mcp_env,
            )
            env = ensure_subprocess_env(exe, extra_env={**adapter_env, "MODOT_CONVERSATION_ID": conversation_id})
            proc_exited_at: float | None = None
            finished_by_terminal_result = False

            proc = subprocess.Popen(
                argv,
                cwd=cwd_str,
                stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                start_new_session=(not IS_WINDOWS),
                creationflags=_CREATE_NO_WINDOW,
            )
            if stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text)
                    proc.stdin.close()
                except OSError:
                    pass

            def _drain_stderr():
                if proc.stderr is None:
                    return
                for ln in proc.stderr:
                    state.touch_activity()
                    s = ln.rstrip("\r\n")
                    if s:
                        stderr_lines.append(s)
                        if len(stderr_lines) > 200:
                            del stderr_lines[:50]

            def _read_stdout():
                if proc.stdout is None:
                    return
                for raw in proc.stdout:
                    state.consume_line(raw)

            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_out = threading.Thread(target=_read_stdout, daemon=True)
            t_err.start()
            t_out.start()
            liveness = _CliLivenessTracker(pid=proc.pid, cwd=cwd_str, started_mono=started_at)

            while proc.poll() is None or t_out.is_alive():
                if should_stop and should_stop():
                    stopped = True
                    _kill_process_tree(proc)
                    break
                now_mono = time.monotonic()
                last_act, last_wall, in_wait, got_term, term_at, term_err = state.snapshot_timing()

                # 1) 防孙进程继承 stdout 挂死：主 CLI 进程已退出时，仅给 1.2s 排空缓冲即收口
                if proc.poll() is not None:
                    if proc_exited_at is None:
                        proc_exited_at = now_mono
                    if not t_out.is_alive() or (now_mono - proc_exited_at) >= _POST_EXIT_STDOUT_DRAIN_SEC:
                        break

                # 2) 已收到结构化终态 result 事件但进程迟迟未退出（典型为 MCP/Node 清理阻塞或孙进程占管道），宽限 2.5s 后安全收口
                if got_term and term_at is not None and (now_mono - term_at) >= _POST_RESULT_EXIT_GRACE_SEC:
                    finished_by_terminal_result = True
                    if proc.poll() is None:
                        _kill_process_tree(proc)
                    break

                # 3) 三层分级超时 + 进程树/工作区活性复核：普通空闲 (idle_limit) / 子代理或长命令等待 (wait_limit) / 单轮总时长硬上限 (wall_limit)
                effective_idle = wait_limit if in_wait else idle_limit
                liveness.maybe_refresh_baseline(now_mono, effective_idle)
                if (now_mono - started_at) > wall_limit:
                    timed_out = True
                    timeout_kind = "wall"
                    _kill_process_tree(proc)
                    break
                if (now_mono - last_act) > effective_idle:
                    alive, alive_reason = liveness.probe_alive(now_mono=now_mono, since_wall=last_wall)
                    if alive:
                        state.extend_activity(alive_reason)
                    else:
                        timed_out = True
                        timeout_kind = "wait" if in_wait else "idle"
                        _kill_process_tree(proc)
                        break
                time.sleep(0.05)

            detached_drain = (proc_exited_at is not None) or finished_by_terminal_result
            t_out.join(timeout=0.35 if detached_drain else 1.5)
            t_err.join(timeout=0.25 if detached_drain else 0.8)
            if finished_by_terminal_result:
                rc = 1 if state.terminal_result_error else 0
            else:
                rc = proc.returncode if proc.returncode is not None else -1
            # 仅在对应读线程已结束时关闭管道，避免 Windows BufferedReader 跨线程锁死
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.stdout is not None and not t_out.is_alive():
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            if proc.stderr is not None and not t_err.is_alive():
                try:
                    proc.stderr.close()
                except OSError:
                    pass
        except OverlayWaitStopped as exc:
            stopped, timed_out = not exc.timed_out, exc.timed_out
            timeout_kind = "wall" if timed_out else ""
            stderr_lines.append(str(exc))
        finally:
            for hook in reversed(cleanup_hooks):
                try:
                    hook()
                except Exception:
                    pass
            for tf in temp_files:
                try:
                    tf.unlink(missing_ok=True)
                except OSError:
                    pass

    reported_model = acp_confirmed_model if exec_mode == "acp" else eff_model
    model_meta_fields: dict[str, Any] = {}
    if exec_mode == "acp":
        model_meta_fields["requestedModel"] = acp_requested_model
        model_meta_fields["confirmedModel"] = acp_confirmed_model
        if acp_model_switch_status:
            model_meta_fields["modelSwitchStatus"] = acp_model_switch_status

    usage_total = state.usage_total
    if exec_mode == "acp":
        usage_total["model"] = acp_confirmed_model
    if int(usage_total.get("contextWindow") or 0) <= 0:
        cw, cw_src = adapter.resolve_context_window(str(usage_total.get("model") or reported_model))
        if cw > 0:
            usage_total["contextWindow"] = cw
            usage_total["contextWindowSource"] = cw_src

    text_out = _resolve_cli_text_output(
        state.final_message,
        state.message_chunks,
        state.chunks_after_final,
        stopped=stopped,
        segments=state.message_segments,
    )
    incomplete_msg = state.has_incomplete_message() or bool(warm_result and warm_result.get("incomplete"))
    exported_messages = state.export_messages(stopped=stopped)
    msg_meta_fields: dict[str, Any] = {}
    if exported_messages:
        msg_meta_fields["messages"] = exported_messages
    if incomplete_msg:
        msg_meta_fields["incomplete"] = True
    after_snap = snapshot_workspace_files(cwd_str, reference=before_snap)
    with state.lock:
        written_paths = set(state.written_paths)
        imported_baselines = dict(state.imported_baselines)
    turn_diff = diff_workspace_snapshots(
        before_snap,
        after_snap,
        cwd_str,
        turn_started_at=turn_started_at,
        written_paths=written_paths,
        imported_baselines=imported_baselines,
    )
    turn_changes = turn_diff.get("changes") or []
    turn_scan_incomplete = bool(turn_diff.get("incomplete"))
    turn_scan_issues = list(turn_diff.get("scanIssues") or [])
    turn_unverified_paths = list(turn_diff.get("unverifiedPaths") or [])
    imported_map: dict[str, str] = {}
    for raw_ip in (turn_diff.get("importedPaths") or ()):
        if raw_ip:
            imported_map[_path_lookup_key(str(raw_ip))] = str(raw_ip)
    if conversation_id:
        try:
            from . import change_history as _CH_IMP

            for raw_ip in _CH_IMP.imported_paths_for_conversation(conversation_id, cwd_str):
                if raw_ip:
                    imported_map.setdefault(_path_lookup_key(str(raw_ip)), str(raw_ip))
        except Exception:
            pass
    for tc in turn_changes:
        if isinstance(tc, dict) and tc.get("path") and tc.get("status") != "imported":
            imported_map.pop(_path_lookup_key(str(tc["path"])), None)
    for wp in written_paths:
        imported_map.pop(_path_lookup_key(str(wp)), None)
    imported_paths_all = set(imported_map.values())

    git_diff = collect_worktree_diff(
        cwd_str,
        imported_paths=imported_paths_all,
        written_paths=written_paths,
        imported_baselines=imported_baselines,
    )
    if git_diff.get("available"):
        diff_info = dict(git_diff)
        if turn_scan_incomplete:
            diff_info["incomplete"] = True
            diff_info["scanIssues"] = turn_scan_issues
            diff_info["unverifiedPaths"] = turn_unverified_paths
        if (
            int(diff_info.get("filesChanged") or 0) == 0
            and int(diff_info.get("importedCount") or 0) == 0
            and int(turn_diff.get("importedCount") or 0) > 0
        ):
            diff_info["importedCount"] = int(turn_diff["importedCount"])
            diff_info["summary"] = turn_diff.get("summary") or f"引入 {diff_info['importedCount']} 个文件"
            diff_info["files"] = [
                f for f in (turn_diff.get("files") or ())
                if isinstance(f, dict) and f.get("status") == "imported"
            ][:80]
    else:
        diff_info = {k: v for k, v in turn_diff.items() if k not in {"changes", "importedPaths"}}
    scan_meta_fields = (
        {
            "turnScanIncomplete": True,
            "turnScanIssues": turn_scan_issues,
            "turnUnverifiedPaths": turn_unverified_paths,
        }
        if turn_scan_incomplete
        else {}
    )
    elapsed_sec = round(time.monotonic() - started_at, 2)
    metrics = {
        "mode": exec_mode,
        "warmHit": warm_hit,
        "firstEventSec": round(state.first_event_at - started_at, 3) if state.first_event_at is not None else None,
        "elapsedSec": elapsed_sec,
        "waitSteps": state.wait_step_count,
        "livenessExtensions": state.liveness_extensions,
        "timeoutKind": timeout_kind or "",
        **({"dispatchId": warm_dispatch_id} if warm_dispatch_id else {}),
        **({"deliveryStatus": "unverified"} if (warm_unverified or warm_stop_uncertain) else {}),
        **({"stopReceiptStatus": warm_stop_receipt_status} if warm_stop_receipt_status else {}),
        **({"modelSwitchStatus": acp_model_switch_status} if acp_model_switch_status else {}),
    }

    if stopped:
        stop_err = "已按你的停止请求终止外部 CLI 进程。"
        if warm_stop_uncertain:
            stop_err = (
                f"已按你的停止请求断开本地连接，但未收到服务端确认停止回执（{warm_stop_receipt_status or 'lost'}），"
                "远端任务停止状态待确认（结果不确定）；已阻止自动重发，请核对后再继续。"
            )
        return {
            "ok": False,
            "stopped": True,
            "code": "interrupted",
            "failureCategory": FailureCategory.UNKNOWN.value,
            "retryable": False,
            "engine": eid,
            "model": reported_model,
            **model_meta_fields,
            "effort": eff_effort,
            "externalSessionId": state.external_session_id,
            "text": text_out,
            **msg_meta_fields,
            "usage": usage_total,
            "stepCount": state.step_count,
            "diff": diff_info,
            "turnChanges": turn_changes,
            **scan_meta_fields,
            "elapsedSec": elapsed_sec,
            "metrics": metrics,
            **({"dispatchId": warm_dispatch_id} if warm_dispatch_id else {}),
            **({"stopReceiptStatus": warm_stop_receipt_status, "stopConfirmed": not warm_stop_uncertain} if warm_stop_receipt_status else {}),
            **({"unverified": True, "stopUncertain": True} if warm_stop_uncertain else {}),
            "error": stop_err,
        }
    if acp_code == "acp_set_model_failed":
        return {
            "ok": False,
            "stopped": False,
            "code": "acp_set_model_failed",
            "failureCategory": FailureCategory.UNKNOWN.value,
            "retryable": False,
            "exitCode": rc,
            "engine": eid,
            "model": reported_model,
            **model_meta_fields,
            "effort": eff_effort,
            "externalSessionId": state.external_session_id,
            "text": text_out,
            **msg_meta_fields,
            "usage": usage_total,
            "stepCount": state.step_count,
            "diff": diff_info,
            "turnChanges": turn_changes,
            **scan_meta_fields,
            "elapsedSec": elapsed_sec,
            "metrics": metrics,
            "error": acp_error or f"ACP 切换模型为「{acp_requested_model}」失败，已中止提交提示。",
        }
    if timed_out:
        if timeout_kind == "wall":
            to_err = f"外部 CLI 总运行时长已达上限（{max(1, int(round(wall_limit / 60.0)))} 分钟），已安全暂停并保留现场。"
        elif timeout_kind == "wait":
            to_err = f"外部 CLI 在等待子会话或审批期间已超过 {max(1, int(round(wait_limit / 60.0)))} 分钟无新进展，已安全暂停。"
        else:
            to_err = f"外部 CLI 连续 {int(round(idle_limit))} 秒无输出活动，已超时并安全终止。"
        to_retryable = (timeout_kind not in {"wall", "wait"}) and bool(str(state.external_session_id or "").strip())
        to_cat = FailureCategory.TRANSIENT.value if to_retryable else FailureCategory.UNKNOWN.value
        return {
            "ok": False,
            "code": "timeout",
            "timeoutKind": timeout_kind or "idle",
            "failureCategory": to_cat,
            "retryable": to_retryable,
            "engine": eid,
            "model": reported_model,
            **model_meta_fields,
            "effort": eff_effort,
            "externalSessionId": state.external_session_id,
            "text": text_out,
            **msg_meta_fields,
            "usage": usage_total,
            "stepCount": state.step_count,
            "diff": diff_info,
            "turnChanges": turn_changes,
            **scan_meta_fields,
            "elapsedSec": elapsed_sec,
            "metrics": metrics,
            **({"dispatchId": warm_dispatch_id} if warm_dispatch_id else {}),
            "error": to_err,
        }
    if warm_unverified:
        reason_detail = warm_unverified_reason or "流连接中断且未核实到终态回执"
        unv_err = (
            f"结果待确认：请求已发送至 {eid} 常驻进程（派发号 {warm_dispatch_id or eff_dispatch_id}），"
            f"但连接中断且无法核实远端最终执行结果（{reason_detail}）。"
            "已阻止自动重发以免重复执行；已收到的输出与工作区文件改动均已保留，请核对后再决定是否继续。"
        )
        return {
            "ok": False,
            "stopped": False,
            "unverified": True,
            "code": "warm_result_unverified",
            "failureCategory": FailureCategory.UNKNOWN.value,
            "retryable": False,
            "dispatchId": warm_dispatch_id or eff_dispatch_id,
            "engine": eid,
            "model": reported_model,
            **model_meta_fields,
            "effort": eff_effort,
            "externalSessionId": state.external_session_id,
            "text": text_out,
            **msg_meta_fields,
            "usage": usage_total,
            "stepCount": state.step_count,
            "diff": diff_info,
            "turnChanges": turn_changes,
            **scan_meta_fields,
            "elapsedSec": elapsed_sec,
            "metrics": metrics,
            "error": unv_err,
        }
    from .engines.approval_bridge import format_headless_permission_error
    headless_perm_err = format_headless_permission_error(eid, "\n".join(stderr_lines))
    if headless_perm_err and not text_out:
        if headless_perm_err not in state.seen_errors:
            state.seen_errors.add(headless_perm_err)
            state.errors.append(headless_perm_err)
            if len(state.failure_events) < 100:
                state.failure_events.append(ir_attention(headless_perm_err, level="error"))
            if on_ir is not None:
                try:
                    on_ir(ir_attention(headless_perm_err, level="error"))
                except Exception:
                    pass
    ok = (rc == 0) and (not incomplete_msg) and not (state.errors and not text_out)
    err_code = "incomplete_stream" if (incomplete_msg and not ok) else ""
    err_msg = ""
    failure_meta_fields: dict[str, Any] = {}
    if not ok:
        if incomplete_msg and rc == 0 and not state.errors and not headless_perm_err:
            err_msg = f"{eid} CLI 输出流在最新一条消息完成前中断，已保留已完成内容与未完成尾部片段。"
            fc = FailureClassification(
                category=FailureCategory.UNKNOWN,
                retryable=False,
                reason=err_msg,
                rule_id="incomplete_stream",
                engine_id=eid,
            )
        else:
            err_msg = (
                "; ".join(state.errors)
                or headless_perm_err
                or ("\n".join(stderr_lines[-8:]) if stderr_lines else f"{eid} CLI 返回非零退出码 {rc}")
            )
            fc = adapter.classify_failure(
                exit_code=rc,
                stdout=(text_out if (rc != 0 and not state.errors and not stderr_lines) else ""),
                stderr="\n".join(stderr_lines),
                events=state.failure_events,
            )
            if fc.category == FailureCategory.VERSION_UNSUPPORTED and not err_code:
                err_code = FailureCategory.VERSION_UNSUPPORTED.value
        failure_meta_fields = {
            "failureCategory": fc.category.value,
            "retryable": bool(fc.retryable),
            **({"failureReason": fc.reason} if fc.reason else {}),
        }
        metrics["failureCategory"] = fc.category.value
        metrics["retryable"] = bool(fc.retryable)
        if eid == "workbuddy" and is_workbuddy_auth_error_text(err_msg + "\n" + text_out):
            record_workbuddy_auth_failure(err_msg)
            invalidate_engine_probe_cache("workbuddy")
    elif eid == "workbuddy":
        clear_workbuddy_auth_failure()
    return {
        "ok": ok,
        "exitCode": rc,
        **({"code": err_code} if err_code else {}),
        **failure_meta_fields,
        "engine": eid,
        "model": reported_model,
        **model_meta_fields,
        "effort": eff_effort,
        "externalSessionId": state.external_session_id,
        "text": text_out,
        **msg_meta_fields,
        "usage": usage_total,
        "stepCount": state.step_count,
        "diff": diff_info,
        "turnChanges": turn_changes,
        **scan_meta_fields,
        "elapsedSec": elapsed_sec,
        "metrics": metrics,
        **({"error": err_msg[:2000]} if err_msg else {}),
    }


# ─────────────────────────── 会话级引擎绑定辅助 ───────────────────────────

def normalize_engine_binding(raw: dict[str, Any] | None) -> dict[str, Any] | None:
    """规范化会话绑定的执行引擎配置（api 或 cli）。"""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    engine = str(raw.get("engine") or "").strip().lower()
    if not kind and engine:
        kind = "cli" if (engine in ENGINE_IDS or engine.startswith("custom")) else "api"
    if kind not in {"api", "cli"}:
        return None
    if kind == "api":
        out = {
            "kind": "api",
            "engine": engine or "modot",
            "profileId": str(raw.get("profileId") or raw.get("modelProfileId") or "").strip(),
            "model": str(raw.get("model") or "").strip(),
            "effort": str(raw.get("effort") or "").strip(),
        }
        return out
    if not engine:
        return None
    return {
        "kind": "cli",
        "engine": engine,
        "model": str(raw.get("model") or "").strip(),
        "effort": str(raw.get("effort") or "").strip(),
        **({"externalSessionId": str(raw["externalSessionId"]).strip()} if raw.get("externalSessionId") else {}),
    }


def resolve_engine_choice(engine: str = "", model: str = "", effort: str = "") -> dict[str, Any] | None:
    """把模型或用户传入的 engine / model / effort 参数解析为标准 engineBinding（支持按名称模糊匹配 API 档案，如 'deepseek'）。"""
    e = str(engine or "").strip().lower()
    m = str(model or "").strip()
    ef = str(effort or "").strip()
    if not e and not m and not ef:
        return None

    cfg = load_config()
    custom_ids = {str(c.get("id") or "").lower() for c in (cfg.get("customEngines") or [])}
    if e in ENGINE_IDS or e in custom_ids:
        return {"kind": "cli", "engine": e, "model": m, "effort": ef}

    # 别名兼容
    alias_map = {
        "antigravity": "agy",
        "codebuddy": "workbuddy",
        "cbc": "workbuddy",
        "claude-code": "claude",
        "claudecode": "claude",
        "cursor-agent": "cursor",
        "cursor-cli": "cursor",
        "gemini-cli": "gemini",
        "github-copilot": "copilot",
        "gh-copilot": "copilot",
        "kimi-code": "kimi",
        "kimi-cli": "kimi",
        "qwen-code": "qwen",
        "qodercli": "qoder",
        "iflow": "qoder",
    }
    if e in alias_map:
        return {"kind": "cli", "engine": alias_map[e], "model": m, "effort": ef}

    # API 档案解析（支持传 profile id、档案名或模型名片段，如 "deepseek" / "grok" / "gemini"）
    from . import models as M
    store = M.load()
    profiles = store.get("profiles") or []
    needle = (m or e).lower()
    matched = None
    if needle and needle not in {"api", "modot"}:
        for p in profiles:
            if str(p.get("id") or "").lower() == needle:
                matched = p
                break
        if matched is None:
            for p in profiles:
                blob = f"{p.get('name', '')} {p.get('model', '')} {p.get('base_url', '')}".lower()
                if needle in blob:
                    matched = p
                    break
    if matched is not None:
        return {
            "kind": "api",
            "engine": "modot",
            "profileId": str(matched["id"]),
            "model": str(matched.get("model") or m),
            "label": str(matched.get("name") or matched.get("model") or matched["id"]),
            "effort": ef,
        }
    if e in {"api", "modot"}:
        return {"kind": "api", "engine": "modot", "profileId": "", "model": m, "effort": ef}
    return None


def list_all_engines_summary(*, origin: str = "", include_quota: bool = False, force: bool = False) -> dict[str, Any]:
    """汇总全部外部 CLI 引擎 + 本机已配置 API 档案 + Modot Local MCP 状态，供前端设置页、左栏与模型自查使用。"""
    cfg = load_config()
    target_ids: list[tuple[str, bool]] = [(eid, include_quota) for eid in ENGINE_IDS]
    for custom in cfg.get("customEngines") or []:
        cid = str(custom.get("id") or "")
        if cid:
            target_ids.append((cid, False))
    with ThreadPoolExecutor(max_workers=max(1, min(12, len(target_ids)))) as pool:
        futs = [pool.submit(probe_engine, eid, force=force, include_quota=inc_q) for eid, inc_q in target_ids]
        cli_rows = [f.result() for f in futs]

    from . import models as M, permissions as _PERM_SUM
    mstore = M.load()
    api_roles_cfg = cfg.get("apiRoles") if isinstance(cfg.get("apiRoles"), dict) else {}
    api_profiles = [
        {
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or p.get("model") or p.get("id") or ""),
            "model": str(p.get("model") or ""),
            "isMain": str(p.get("id") or "") == str(mstore.get("main") or ""),
            "roleNote": str((api_roles_cfg.get(str(p.get("id") or "")) or {}).get("roleNote") or ""),
            "costTier": str((api_roles_cfg.get(str(p.get("id") or "")) or {}).get("costTier") or ""),
        }
        for p in (mstore.get("profiles") or [])
        if isinstance(p, dict) and p.get("id")
    ]

    groups_view = [
        {
            "id": gk,
            "label": gm["label"],
            "description": gm["description"],
            "enabled": bool((cfg.get("mcpGroups") or {}).get(gk, gm.get("defaultEnabled"))),
        }
        for gk, gm in MODOT_MCP.CAPABILITY_GROUPS.items()
    ]
    dispatch_policy = {
        "inheritParentPermission": _PERM_SUM.inherit_parent_permission(),
        "allowAutonomousCrossProject": _PERM_SUM.allow_autonomous_cross_project(),
        "allowAgentCreateProject": _PERM_SUM.allow_agent_create_project(),
        "maxConcurrentChildren": 8,
    }
    return {
        "ok": True,
        "engines": cli_rows,
        "apiProfiles": api_profiles,
        "mcpGroups": groups_view,
        "dispatchPolicy": dispatch_policy,
        "externalMcp": external_mcp_snippets(origin, cfg),
        "rosterPresets": _all_roster_presets(cfg),
        "activeRosterPresetId": str(cfg.get("activeRosterPresetId") or ""),
    }

