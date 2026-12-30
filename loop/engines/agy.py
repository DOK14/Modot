#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Google Antigravity (AGY) CLI 薄适配器（基于统一 ACP 薄底座 + stream-json IR + 工作区 MCP 注入）。"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from collections import deque
import copy
import ctypes
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

from ..filelock import FileLock, atomic_json
from .acp_base import (
    AcpEngineAdapter, AcpEngineSpec, EngineCapabilities,
    _resolve_worktree_common_git_dir, acp_list_sessions, normalize_acp_cwd,
)
from .common import (
    CRASH_EXIT_CODES, FailureCategory, FailureRule,
    IS_WINDOWS, _DEFAULT_MODELS, _canonical_cwd, _ce_attr,
    _classify_tool_kind, _format_reset_countdown, _human_tool_title, _norm_dir,
    _run_quick_cmd, _wrap_windows_argv, detect_executable, ensure_subprocess_env,
    failure_rule, ir_attention, ir_message, ir_session, ir_step, ir_thought,
    ir_usage, load_config,
)
from .workspace_diff import _kill_process_tree

_OVERLAY_LOGGER = logging.getLogger(__name__)
_AGY_MCP_LOCKS_GUARD = threading.Lock()
_AGY_MCP_LOCKS: dict[str, threading.Lock] = {}
_OVERLAY_PROCESS_TOKEN = uuid.uuid4().hex
_OVERLAY_LOCAL_LOCK = threading.Lock()
_OVERLAY_LOCAL_HOLDS: dict[str, tuple[FileLock, Path]] = {}
_OVERLAY_CONFLICTS_LOCK = threading.Lock()
_OVERLAY_CONFLICTS: dict[str, deque[dict[str, Any]]] = {}
_OVERLAY_EXCLUDE_HEADER = "# Modot ephemeral MCP config (local exclude)"
_MISSING = object()
_UNSET = object()
_OVERLAY_LOCK_TIMEOUT_SEC = 10.0


def _agy_workspace_lock(cwd: Path) -> threading.Lock:
    key = _norm_dir(str(cwd))
    with _AGY_MCP_LOCKS_GUARD:
        lock = _AGY_MCP_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _AGY_MCP_LOCKS[key] = lock
        return lock


def _resolve_git_info_exclude_path(root: Path) -> Path | None:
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
            return None
        return git_dir / "info" / "exclude"
    except OSError:
        return None


def _ensure_git_info_exclude(root: Path, patterns: tuple[str, ...]) -> None:
    """将临时 MCP 配置文件加入本地 `.git/info/exclude`（绝不修改受跟踪的 `.gitignore`），防止 `MODOT_MCP_TOKEN` 出现在 `git status` 或被误提交。"""
    try:
        excl = _resolve_git_info_exclude_path(root)
        if excl is None:
            return
        excl.parent.mkdir(parents=True, exist_ok=True)
        existing = excl.read_text(encoding="utf-8", errors="replace").splitlines() if excl.is_file() else []
        existing_set = {ln.strip() for ln in existing}
        to_add = [p for p in patterns if p not in existing_set]
        if to_add:
            prefix = ("\n" if existing and existing[-1].strip() else "")
            if _OVERLAY_EXCLUDE_HEADER not in existing_set:
                block = prefix + _OVERLAY_EXCLUDE_HEADER + "\n" + "\n".join(to_add) + "\n"
            else:
                block = prefix + "\n".join(to_add) + "\n"
            with excl.open("a", encoding="utf-8") as fh:
                fh.write(block)
    except OSError:
        pass


def _overlay_state_dir() -> Path:
    override = (os.environ.get("MODOT_OVERLAY_STATE_DIR") or "").strip()
    if override:
        base = Path(override)
    else:
        user_tag = ""
        try:
            if hasattr(os, "getuid"):
                user_tag = f"u{os.getuid()}"
            else:
                uname = os.environ.get("USERNAME") or os.environ.get("USER") or "user"
                user_tag = hashlib.sha256(uname.encode("utf-8", errors="replace")).hexdigest()[:10]
        except Exception:
            user_tag = "default"
        base = Path(tempfile.gettempdir()) / f"modot-overlay-leases-{user_tag}"
    base.mkdir(parents=True, exist_ok=True)
    if not IS_WINDOWS:
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    return base


def _canonical_overlay_target(cfg_path: Path) -> str:
    try:
        resolved = os.path.realpath(str(cfg_path))
    except OSError:
        resolved = os.path.abspath(str(cfg_path))
    return os.path.normcase(resolved)


def _overlay_target_key(cfg_path: Path) -> str:
    canon = _canonical_overlay_target(cfg_path)
    return hashlib.sha256(canon.encode("utf-8", errors="replace")).hexdigest()[:24]


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".modot-ov-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        deadline = time.monotonic() + 1.5
        while True:
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError as err:
                transient = (
                    IS_WINDOWS
                    and (getattr(err, "winerror", None) in (5, 32, 33) or err.errno == 13)
                )
                if not transient or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_bytes_retry(path: Path) -> bytes | None:
    deadline = time.monotonic() + 1.0
    while True:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except PermissionError as err:
            transient = (
                IS_WINDOWS
                and (getattr(err, "winerror", None) in (5, 32, 33) or err.errno == 13)
            )
            if not transient or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _record_overlay_conflict(target_key: str, *, target_path: str, kind: str, detail: str) -> None:
    entry = {
        "ts": time.time(),
        "targetPath": target_path,
        "kind": kind,
        "detail": detail,
    }
    with _OVERLAY_CONFLICTS_LOCK:
        buf = _OVERLAY_CONFLICTS.setdefault(target_key, deque(maxlen=32))
        buf.append(entry)
    _OVERLAY_LOGGER.warning("MCP overlay conflict [%s] on %s: %s", kind, target_path, detail)


def _normalize_overlay_rel_path(rel_path: str) -> str:
    norm_rel = str(rel_path or "").replace("\\", "/")
    while norm_rel.startswith("./"):
        norm_rel = norm_rel[2:]
    return norm_rel.lstrip("/")


def get_overlay_conflicts(cwd: str | Path, rel_path: str) -> list[dict[str, Any]]:
    """Return recorded non-sensitive overlay conflict diagnostics for `<cwd>/<rel_path>`."""
    norm_rel = _normalize_overlay_rel_path(rel_path)
    if not cwd or not norm_rel:
        return []
    key = _overlay_target_key(Path(cwd) / norm_rel)
    with _OVERLAY_CONFLICTS_LOCK:
        return list(_OVERLAY_CONFLICTS.get(key) or ())


def _get_process_create_time(pid: int) -> int | str | None:
    if pid <= 0:
        return None
    if IS_WINDOWS:
        try:
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_proc = k32.OpenProcess
            open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_proc.restype = wintypes.HANDLE
            close_handle = k32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            get_times = k32.GetProcessTimes
            get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
            get_times.restype = wintypes.BOOL

            handle = open_proc(0x1000, False, int(pid))
            if not handle:
                return None
            try:
                vals = [ctypes.c_ulonglong() for _ in range(4)]
                if not get_times(handle, *(ctypes.byref(v) for v in vals)):
                    return None
                if vals[1].value != 0:
                    return None
                return int(vals[0].value)
            finally:
                close_handle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = raw.rfind(")")
            if rparen >= 0:
                fields = raw[rparen + 2 :].split()
                if len(fields) >= 20:
                    if fields[0] in ("Z", "X", "x"):
                        return None
                    return int(fields[19])
        except (OSError, ValueError):
            return None
    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
        except Exception:
            return None
    return None


def _is_process_alive(pid: int, expected_create_time: int | str | None) -> bool | None:
    """Return True if process with matching identity is live, False if confirmed dead/reused, None if indeterminate."""
    if pid <= 0:
        return False
    if IS_WINDOWS:
        try:
            from ctypes import wintypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            open_proc = k32.OpenProcess
            open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            open_proc.restype = wintypes.HANDLE
            close_handle = k32.CloseHandle
            close_handle.argtypes = [wintypes.HANDLE]
            close_handle.restype = wintypes.BOOL
            get_times = k32.GetProcessTimes
            get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
            get_times.restype = wintypes.BOOL
            get_exit = k32.GetExitCodeProcess
            get_exit.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            get_exit.restype = wintypes.BOOL

            ctypes.set_last_error(0)
            handle = open_proc(0x1000, False, int(pid))
            if not handle:
                err = ctypes.get_last_error()
                if err == 5:  # ERROR_ACCESS_DENIED -> live process owned by another context
                    return None
                return False
            try:
                exit_code = wintypes.DWORD(0)
                if get_exit(handle, ctypes.byref(exit_code)) and exit_code.value != 259:
                    return False
                vals = [ctypes.c_ulonglong() for _ in range(4)]
                if get_times(handle, *(ctypes.byref(v) for v in vals)):
                    if vals[1].value != 0:
                        return False
                    if expected_create_time is not None and int(vals[0].value) != int(expected_create_time):
                        return False
                return True
            finally:
                close_handle(handle)
        except Exception:
            return None

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False

    if expected_create_time is not None:
        cur_ct = _get_process_create_time(pid)
        if cur_ct is None:
            return False if sys.platform.startswith("linux") else None
        if cur_ct != expected_create_time:
            return False
    return True


def _acquire_local_hold(lease_id: str, hold_path: Path) -> bool:
    lk = FileLock(hold_path, timeout=1.0)
    if not lk.acquire():
        return False
    with _OVERLAY_LOCAL_LOCK:
        _OVERLAY_LOCAL_HOLDS[lease_id] = (lk, hold_path)
    return True


def _release_local_hold(lease_id: str) -> None:
    with _OVERLAY_LOCAL_LOCK:
        item = _OVERLAY_LOCAL_HOLDS.pop(lease_id, None)
    if item is None:
        return
    lk, hold_path = item
    try:
        lk.release()
    except Exception:
        pass
    try:
        hold_path.unlink(missing_ok=True)
    except OSError:
        pass


def _cleanup_dead_hold_file(lease: dict[str, Any], state_dir: Path) -> None:
    hold_name = str(lease.get("holdFile") or "").strip()
    if not hold_name:
        return
    try:
        (state_dir / hold_name).unlink(missing_ok=True)
    except OSError:
        pass


def _is_lease_alive(lease: dict[str, Any], state_dir: Path) -> bool:
    if not isinstance(lease, dict):
        return False
    lease_id = str(lease.get("leaseId") or "")
    proc_token = str(lease.get("processToken") or "")
    if proc_token and proc_token == _OVERLAY_PROCESS_TOKEN:
        with _OVERLAY_LOCAL_LOCK:
            return lease_id in _OVERLAY_LOCAL_HOLDS

    pid = lease.get("pid")
    create_time = lease.get("createTime")
    if isinstance(pid, int) and pid > 0:
        if pid == os.getpid() and proc_token and proc_token != _OVERLAY_PROCESS_TOKEN:
            return False
        alive_os = _is_process_alive(pid, create_time)
        if alive_os is False:
            return False

    hold_name = str(lease.get("holdFile") or "").strip()
    if hold_name:
        hold_path = state_dir / hold_name
        if not hold_path.exists():
            return False
        probe = FileLock(hold_path, timeout=0, create_parent=False)
        if probe.acquire():
            probe.release()
            try:
                hold_path.unlink(missing_ok=True)
            except OSError:
                pass
            return False
        return True

    if isinstance(pid, int) and pid > 0:
        return _is_process_alive(pid, create_time) is not False
    return False


def _is_mcp_server_spec(val: Any) -> bool:
    return isinstance(val, dict) and ("command" in val or "url" in val)


def _deep_merge_json(dst: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(dst)
    for k, v in patch.items():
        cur = out.get(k)
        if isinstance(v, dict) and isinstance(cur, dict):
            if _is_mcp_server_spec(cur) and _is_mcp_server_spec(v):
                out[k] = copy.deepcopy(v)
            else:
                out[k] = _deep_merge_json(cur, v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _combine_lease_patches(leases: list[dict[str, Any]]) -> dict[str, Any]:
    combined: dict[str, Any] = {}
    for lease in leases:
        patch = lease.get("patch")
        if isinstance(patch, dict):
            combined = _deep_merge_json(combined, patch)
    return combined


def _reconcile_user_obj(
    cur_obj: dict[str, Any],
    prev_base: Any,
    prev_injected: dict[str, Any],
    *,
    conflicts_out: list[dict[str, str]],
    path: tuple[str, ...] = (),
) -> tuple[dict[str, Any], bool]:
    """Strip ONLY provably-injected temporary fields from `cur_obj`, preserving all user edits/additions."""
    out: dict[str, Any] = {}
    removed_any = False
    for k, cur_val in cur_obj.items():
        if k not in prev_injected:
            out[k] = copy.deepcopy(cur_val)
            continue
        inj_val = prev_injected[k]
        had_base = isinstance(prev_base, dict) and (k in prev_base)
        base_val = prev_base[k] if had_base else _MISSING

        # Recurse into container namespaces (e.g. mcpServers, modelConfigs, model) BEFORE equality
        # shortcuts so user deletions of sibling keys inside those containers are never resurrected.
        if isinstance(cur_val, dict) and isinstance(inj_val, dict) and not _is_mcp_server_spec(inj_val):
            sub_base, sub_removed = _reconcile_user_obj(
                cur_val,
                base_val if (had_base and isinstance(base_val, dict)) else _MISSING,
                inj_val,
                conflicts_out=conflicts_out,
                path=(*path, k),
            )
            if sub_removed:
                removed_any = True
            if sub_base or had_base:
                out[k] = sub_base
            continue

        if cur_val == inj_val:
            removed_any = True
            if had_base:
                out[k] = copy.deepcopy(base_val)
            continue

        # Value was modified by user/external writer: ownership cannot be proven ours -> preserve it!
        out[k] = copy.deepcopy(cur_val)
        conflicts_out.append({
            "kind": "injected_key_modified",
            "keyPath": ".".join((*path, k)),
        })
    return out, removed_any


def _parse_strict_json_dict(raw: bytes) -> dict[str, Any] | None:
    try:
        text = raw.decode("utf-8")
        parsed = json.loads(text)
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _load_overlay_state(state_path: Path) -> dict[str, Any] | None:
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _save_overlay_state(state_path: Path, state: dict[str, Any]) -> None:
    atomic_json(state_path, state)
    if not IS_WINDOWS:
        try:
            os.chmod(state_path, 0o600)
        except OSError:
            pass


def _git_exclude_acquire(root: Path, target_key: str, patterns: tuple[str, ...], state_dir: Path) -> None:
    excl = _resolve_git_info_exclude_path(root)
    if excl is None or not patterns:
        return
    clean_pats = [str(p).strip() for p in patterns if str(p).strip()]
    if not clean_pats:
        return
    excl_key = _overlay_target_key(excl)
    excl_lock = FileLock(state_dir / f"gitexcl-{excl_key}.lck", timeout=_OVERLAY_LOCK_TIMEOUT_SEC)
    excl_state_path = state_dir / f"gitexcl-{excl_key}.json"
    try:
        with excl_lock:
            tracked = _load_overlay_state(excl_state_path) or {}
            pat_map_raw = tracked.get("patterns") if isinstance(tracked.get("patterns"), dict) else {}
            pat_map: dict[str, list[str]] = {}
            for p, holders in pat_map_raw.items():
                if isinstance(holders, list):
                    alive_holders = [
                        str(h) for h in holders
                        if str(h) == target_key or (state_dir / f"{h}.state.json").is_file()
                    ]
                    if alive_holders:
                        pat_map[str(p)] = alive_holders

            excl.parent.mkdir(parents=True, exist_ok=True)
            existing_lines = excl.read_text(encoding="utf-8", errors="replace").splitlines() if excl.is_file() else []
            existing_set = {ln.strip() for ln in existing_lines}
            to_append: list[str] = []
            for pat in clean_pats:
                if pat in pat_map:
                    if target_key not in pat_map[pat]:
                        pat_map[pat].append(target_key)
                    if pat not in existing_set:
                        to_append.append(pat)
                elif pat not in existing_set:
                    pat_map[pat] = [target_key]
                    to_append.append(pat)
                # Else: pattern already existed in user's .git/info/exclude -> do not claim ownership!

            if to_append:
                prefix = ("\n" if existing_lines and existing_lines[-1].strip() else "")
                if _OVERLAY_EXCLUDE_HEADER not in existing_set:
                    block = prefix + _OVERLAY_EXCLUDE_HEADER + "\n" + "\n".join(to_append) + "\n"
                else:
                    block = prefix + "\n".join(to_append) + "\n"
                with excl.open("a", encoding="utf-8") as fh:
                    fh.write(block)
            if pat_map:
                _save_overlay_state(excl_state_path, {"patterns": pat_map})
    except (OSError, TimeoutError):
        pass


def _git_exclude_release(root: Path, target_key: str, state_dir: Path) -> None:
    excl = _resolve_git_info_exclude_path(root)
    if excl is None:
        return
    excl_key = _overlay_target_key(excl)
    excl_state_path = state_dir / f"gitexcl-{excl_key}.json"
    if not excl_state_path.is_file():
        return
    excl_lock = FileLock(state_dir / f"gitexcl-{excl_key}.lck", timeout=_OVERLAY_LOCK_TIMEOUT_SEC)
    try:
        with excl_lock:
            tracked = _load_overlay_state(excl_state_path)
            if not tracked or not isinstance(tracked.get("patterns"), dict):
                excl_state_path.unlink(missing_ok=True)
                return
            pat_map: dict[str, list[str]] = {}
            to_remove: set[str] = set()
            for pat, holders in tracked["patterns"].items():
                if not isinstance(holders, list):
                    continue
                kept = [
                    str(h) for h in holders
                    if str(h) != target_key and (state_dir / f"{h}.state.json").is_file()
                ]
                if kept:
                    pat_map[str(pat)] = kept
                else:
                    to_remove.add(str(pat))

            if to_remove and excl.is_file():
                lines = excl.read_text(encoding="utf-8", errors="replace").splitlines()
                new_lines: list[str] = []
                for ln in lines:
                    stripped = ln.strip()
                    if stripped in to_remove:
                        continue
                    if not pat_map and stripped == _OVERLAY_EXCLUDE_HEADER:
                        continue
                    new_lines.append(ln)
                while new_lines and not new_lines[-1].strip() and (not lines or lines[-1].strip() != ""):
                    new_lines.pop()
                content = ("\n".join(new_lines) + "\n") if new_lines else ""
                _atomic_write_bytes(excl, content.encode("utf-8"))

            if pat_map:
                _save_overlay_state(excl_state_path, {"patterns": pat_map})
            else:
                excl_state_path.unlink(missing_ok=True)
    except (OSError, TimeoutError):
        pass


def _inspect_overlay_disk(
    cfg_path: Path,
    state: dict[str, Any],
    *,
    target_key: str,
    target_path_str: str,
) -> tuple[str, bool, list[dict[str, str]]]:
    """Inspect current disk file relative to `state["lastRendered"]` and reconcile user edits into `state["baseObj"]`.

    Returns `(disk_status, removed_any, conflicts)` where `disk_status` is one of:
    `"unchanged"`, `"absent"`, `"user_json_dict"`, `"unparseable_or_replaced"`.
    """
    last_rendered = state.get("lastRendered") if isinstance(state.get("lastRendered"), dict) else {}
    last_sha = last_rendered.get("rawSha256")
    last_base = last_rendered.get("baseObj") if isinstance(last_rendered.get("baseObj"), dict) else {}
    last_injected = last_rendered.get("injected") if isinstance(last_rendered.get("injected"), dict) else {}

    cur_bytes = _read_bytes_retry(cfg_path)
    if cur_bytes is None:
        if last_sha is not None:
            state["userDeleted"] = True
            state["userModified"] = True
        return "absent", False, []

    if last_sha is not None and _sha256_bytes(cur_bytes) == last_sha:
        return "unchanged", False, []

    parsed = _parse_strict_json_dict(cur_bytes)
    if parsed is None:
        _record_overlay_conflict(
            target_key,
            target_path=target_path_str,
            kind="unparseable_or_replaced",
            detail="Target config file was externally modified to non-JSON or non-object content; preserving disk bytes untouched.",
        )
        return "unparseable_or_replaced", False, [{"kind": "unparseable_or_replaced"}]

    conflicts: list[dict[str, str]] = []
    new_base, removed_any = _reconcile_user_obj(
        parsed,
        last_base,
        last_injected,
        conflicts_out=conflicts,
    )
    for c in conflicts:
        _record_overlay_conflict(
            target_key,
            target_path=target_path_str,
            kind=c.get("kind") or "injected_key_modified",
            detail=f"Key '{c.get('keyPath') or ''}' was modified while overlay was active; preserving user value.",
        )
    state["userModified"] = True
    state["userDeleted"] = False
    state["baseObj"] = new_base
    return "user_json_dict", removed_any, conflicts


def _remove_empty_created_parent(parent_dir: Path, root: Path, dir_existed: bool) -> None:
    if dir_existed or parent_dir == root or not parent_dir.is_dir():
        return
    try:
        if not any(parent_dir.iterdir()):
            parent_dir.rmdir()
    except OSError:
        pass


def _render_active_leases(
    cfg_path: Path,
    state: dict[str, Any],
    leases: list[dict[str, Any]],
) -> None:
    base_obj = state.get("baseObj") if isinstance(state.get("baseObj"), dict) else {}
    combined_patch = _combine_lease_patches(leases)
    merged = _deep_merge_json(base_obj, combined_patch)
    rendered_bytes = (json.dumps(merged, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(cfg_path, rendered_bytes)
    state["leases"] = leases
    state["lastRendered"] = {
        "rawSha256": _sha256_bytes(rendered_bytes),
        "baseObj": copy.deepcopy(base_obj),
        "injected": copy.deepcopy(combined_patch),
    }


def describe_overlay_file_state(cwd: str | Path, rel_path: str) -> dict[str, Any] | None:
    """Read-only inspection of active overlay state for `<cwd>/<rel_path>` (used by diff filtering)."""
    norm_rel = _normalize_overlay_rel_path(rel_path)
    if not cwd or not norm_rel:
        return None
    cfg_path = Path(cwd) / norm_rel
    state_dir = _overlay_state_dir()
    target_key = _overlay_target_key(cfg_path)
    state = _load_overlay_state(state_dir / f"{target_key}.state.json")
    if not state:
        return None
    live_leases = [l for l in (state.get("leases") or []) if _is_lease_alive(l, state_dir)]
    if not live_leases:
        return None
    last_rendered = state.get("lastRendered") if isinstance(state.get("lastRendered"), dict) else {}
    return {
        "liveLeaseCount": len(live_leases),
        "userModified": bool(state.get("userModified")),
        "userDeleted": bool(state.get("userDeleted")),
        "lastSha256": last_rendered.get("rawSha256"),
        "baseObj": copy.deepcopy(last_rendered.get("baseObj")) if isinstance(last_rendered.get("baseObj"), dict) else {},
        "injected": copy.deepcopy(last_rendered.get("injected")) if isinstance(last_rendered.get("injected"), dict) else {},
    }


def _has_ephemeral_marker_bytes(raw: bytes) -> bool:
    return (
        (b"MODOT_MCP_TOKEN" in raw and (b"loop.modot_mcp_server" in raw or b"mcp-server" in raw))
        or b'"_modotEphemeral"' in raw
    )


def _strip_ephemeral_for_diff(
    raw: bytes | dict[str, Any] | None,
    active_injected: dict[str, Any] | None = None,
    active_base: dict[str, Any] | None = None,
) -> tuple[bool, Any]:
    """Return `(had_ephemeral, canonical_user_view)` for comparing before/after snapshots."""
    if raw is None:
        return False, None
    if not isinstance(raw, bytes):
        return False, raw
    parsed = _parse_strict_json_dict(raw)
    if parsed is None:
        return False, raw

    cleaned = copy.deepcopy(parsed)
    had_eph = False

    if isinstance(active_injected, dict) and active_injected:
        stripped, removed_any = _reconcile_user_obj(
            cleaned,
            active_base if isinstance(active_base, dict) else _MISSING,
            active_injected,
            conflicts_out=[],
        )
        if removed_any:
            cleaned = stripped
            had_eph = True

    if cleaned.pop("_modotEphemeral", None) is not None:
        had_eph = True

    servers = cleaned.get("mcpServers")
    if isinstance(servers, dict) and isinstance(servers.get("modot"), dict):
        modot_str = json.dumps(servers["modot"], ensure_ascii=False)
        if "MODOT_MCP_TOKEN" in modot_str and ("loop.modot_mcp_server" in modot_str or "mcp-server" in modot_str):
            del servers["modot"]
            had_eph = True
            if not servers:
                cleaned.pop("mcpServers", None)

    if _has_ephemeral_marker_bytes(raw) and cleaned:
        synthetic_keys = {"MODOT_MCP_TOKEN", "cmd", "command", "args", "env", "_modotEphemeral"}
        if set(cleaned.keys()) <= synthetic_keys:
            cleaned = {}
            had_eph = True

    return had_eph, cleaned


def is_ephemeral_only_mcp_diff(
    root: Path,
    norm_rel: str,
    *,
    b_raw: bytes | dict[str, Any] | None | object = _UNSET,
    a_raw: bytes | dict[str, Any] | None | object = _UNSET,
    head_loader: Callable[[], bytes | None] | None = None,
    warm_pool_owned: bool = False,
) -> bool:
    """Return True ONLY when the observed file difference consists exclusively of Modot ephemeral overlay fields."""
    ov_state = describe_overlay_file_state(root, norm_rel)
    has_live = ov_state is not None
    active_inj = ov_state["injected"] if has_live else None
    active_base = ov_state["baseObj"] if has_live else None

    # Pattern 1: Both before and after versions explicitly supplied (diff_workspace_snapshots)
    if b_raw is not _UNSET and a_raw is not _UNSET:
        b_eph, b_view = _strip_ephemeral_for_diff(b_raw, active_inj, active_base)
        a_eph, a_view = _strip_ephemeral_for_diff(a_raw, active_inj, active_base)
        if not b_eph and not a_eph and not has_live and not warm_pool_owned:
            return False
        if b_view is None and isinstance(a_view, dict) and not a_view and (a_eph or warm_pool_owned):
            return True
        if a_view is None and isinstance(b_view, dict) and not b_view and (b_eph or warm_pool_owned):
            return True
        return b_view == a_view and (b_eph or a_eph or warm_pool_owned)

    # Pattern 2: Only after version supplied (turn_rewind single-file check)
    if a_raw is not _UNSET and b_raw is _UNSET:
        if isinstance(a_raw, bytes) and has_live and not ov_state["userModified"]:
            if ov_state["lastSha256"] and _sha256_bytes(a_raw) == ov_state["lastSha256"]:
                return True
        a_eph, a_view = _strip_ephemeral_for_diff(a_raw, active_inj, active_base)
        if a_eph and isinstance(a_view, dict) and not a_view:
            return True
        return False

    # Pattern 3: Neither supplied (collect_worktree_diff inspecting current working tree vs HEAD)
    cfg_path = root / norm_rel
    disk_raw: bytes | None = None
    try:
        if cfg_path.is_file() and cfg_path.stat().st_size <= 256 * 1024:
            disk_raw = cfg_path.read_bytes()
    except OSError:
        disk_raw = None

    disk_has_marker = isinstance(disk_raw, bytes) and _has_ephemeral_marker_bytes(disk_raw)
    if not has_live and not disk_has_marker and not warm_pool_owned:
        return False

    head_raw = head_loader() if callable(head_loader) else None
    return is_ephemeral_only_mcp_diff(
        root,
        norm_rel,
        b_raw=head_raw,
        a_raw=disk_raw,
        warm_pool_owned=warm_pool_owned,
    )


class OverlayWaitStopped(Exception):
    def __init__(self, timed_out: bool):
        super().__init__("等待工作区配置超时" if timed_out else "已停止等待工作区配置")
        self.timed_out = timed_out


_overlay_wait = ContextVar("overlay_wait", default=None)


@contextmanager
def overlay_wait_controls(should_stop, deadline=None):
    token = _overlay_wait.set((should_stop, deadline))
    try:
        yield
    finally:
        _overlay_wait.reset(token)


def _patch_conflicts(left, right):
    for name in left.keys() & right.keys():
        a, b = left[name], right[name]
        if a == b:
            continue
        # Server definitions are atomic. Never merge credentials from two sessions.
        if (not isinstance(a, dict) or not isinstance(b, dict)
                or _is_mcp_server_spec(a) or _is_mcp_server_spec(b)
                or _patch_conflicts(a, b)):
            return True
    return False


@contextmanager
def _overlay_write_slot(mem_lock, lock_path, state_path, patch):
    # Only hold writer locks while checking and publishing. Cleanup needs both
    # locks to release an earlier claim. Recheck after every wait and process exit.
    controls = _overlay_wait.get()
    while True:
        if controls:
            should_stop, deadline = controls
            if should_stop and should_stop():
                raise OverlayWaitStopped(False)
            if deadline is not None and time.monotonic() >= deadline:
                raise OverlayWaitStopped(True)
        with mem_lock, FileLock(lock_path, timeout=_OVERLAY_LOCK_TIMEOUT_SEC):
            state = _load_overlay_state(state_path)
            live = []
            for lease in (state or {}).get("leases") or ():
                if _is_lease_alive(lease, state_path.parent):
                    live.append(lease)
                else:
                    _cleanup_dead_hold_file(lease, state_path.parent)
            conflicts = [l for l in live if _patch_conflicts(l.get("patch") or {}, patch)]
            if not conflicts:
                yield state, live
                return
            if any(
                l.get("processToken") == _OVERLAY_PROCESS_TOKEN and l.get("ownerThread") == threading.get_ident()
                for l in conflicts
            ):
                raise RuntimeError("当前调用仍持有同一工作区配置，请先释放原租约")
        time.sleep(0.05)


def prepare_workspace_json_overlay(
    cwd: str | Path,
    rel_path: str,
    patch: dict[str, Any],
    *,
    exclude_patterns: tuple[str, ...] | None = None,
) -> Callable[[], None] | None:
    """跨进程、多会话安全地将临时 JSON 覆盖项（MCP / 推理配置）合并写入 `<workspace>/<rel_path>`，
    通过租约协调避免多任务互踩与崩溃残留，并在清理时保护用户的手工编辑、删除或外部替换。"""
    if not cwd or not rel_path or not isinstance(patch, dict) or not patch:
        return None
    root = Path(cwd)
    if not root.is_dir():
        return None
    norm_rel = _normalize_overlay_rel_path(rel_path)
    if not norm_rel:
        return None

    cfg_path = root / norm_rel
    parent_dir = cfg_path.parent
    state_dir = _overlay_state_dir()
    target_key = _overlay_target_key(cfg_path)
    target_path_str = _canonical_overlay_target(cfg_path)
    lock_path = state_dir / f"{target_key}.lck"
    state_path = state_dir / f"{target_key}.state.json"
    patterns = tuple(exclude_patterns) if exclude_patterns is not None else (norm_rel,)

    lease_id = uuid.uuid4().hex
    hold_name = f"{target_key}.{lease_id}.hold"
    hold_path = state_dir / hold_name
    mem_lock = _agy_workspace_lock(root)

    with _overlay_write_slot(mem_lock, lock_path, state_path, patch) as (state, live_leases):
        if state is not None:
            disk_status, _removed_any, _conflicts = _inspect_overlay_disk(
                cfg_path,
                state,
                target_key=target_key,
                target_path_str=target_path_str,
            )
            if disk_status == "unparseable_or_replaced":
                if not live_leases:
                    state_path.unlink(missing_ok=True)
                    _git_exclude_release(root, target_key, state_dir)
                else:
                    state["leases"] = live_leases
                    _save_overlay_state(state_path, state)
                return None
            if disk_status == "absent":
                # User deleted the file while previous leases were active (or after crash).
                # Never resurrect pre-delete original bytes; treat base as absent/empty.
                state["baseObj"] = {}
                if not live_leases:
                    state["orig"] = {
                        "dirExisted": parent_dir.is_dir(),
                        "fileExisted": False,
                        "rawBase64": None,
                        "rawSha256": None,
                    }
                    state["userModified"] = False
                    state["userDeleted"] = False
        else:
            dir_existed = parent_dir.is_dir()
            orig_bytes = _read_bytes_retry(cfg_path)
            file_existed = orig_bytes is not None
            base_obj: dict[str, Any] = {}
            if orig_bytes is not None:
                parsed = _parse_strict_json_dict(orig_bytes)
                if parsed is None:
                    _record_overlay_conflict(
                        target_key,
                        target_path=target_path_str,
                        kind="preexisting_unparseable_or_non_object",
                        detail="Existing target config file is not a valid JSON object; refusing to overwrite user data.",
                    )
                    return None
                base_obj = parsed
            state = {
                "version": 1,
                "targetPath": target_path_str,
                "orig": {
                    "dirExisted": dir_existed,
                    "fileExisted": file_existed,
                    "rawBase64": base64.b64encode(orig_bytes).decode("ascii") if orig_bytes is not None else None,
                    "rawSha256": _sha256_bytes(orig_bytes) if orig_bytes is not None else None,
                },
                "baseObj": base_obj,
                "userModified": False,
                "userDeleted": False,
                "leases": [],
                "lastRendered": {"rawSha256": None, "baseObj": copy.deepcopy(base_obj), "injected": {}},
            }

        if not _acquire_local_hold(lease_id, hold_path):
            return None

        my_pid = os.getpid()
        lease_entry = {
            "leaseId": lease_id,
            "createdAt": time.time(),
            "pid": my_pid,
            "createTime": _get_process_create_time(my_pid),
            "processToken": _OVERLAY_PROCESS_TOKEN,
            "ownerThread": threading.get_ident(),
            "holdFile": hold_name,
            "patch": copy.deepcopy(patch),
        }
        live_leases.append(lease_entry)
        try:
            _render_active_leases(cfg_path, state, live_leases)
            _save_overlay_state(state_path, state)
            _git_exclude_acquire(root, target_key, patterns, state_dir)
        except Exception:
            _release_local_hold(lease_id)
            raise

    cleaned_flag = [False]
    cleaned_guard = threading.Lock()

    def _cleanup() -> None:
        with cleaned_guard:
            if cleaned_flag[0]:
                return
            cleaned_flag[0] = True
        with mem_lock:
            file_lock = FileLock(lock_path, timeout=_OVERLAY_LOCK_TIMEOUT_SEC)
            try:
                with file_lock:
                    _release_local_hold(lease_id)
                    cur_state = _load_overlay_state(state_path)
                    if cur_state is None:
                        _git_exclude_release(root, target_key, state_dir)
                        return

                    remaining: list[dict[str, Any]] = []
                    for item in cur_state.get("leases") or []:
                        if not isinstance(item, dict):
                            continue
                        if str(item.get("leaseId") or "") == lease_id:
                            continue
                        if _is_lease_alive(item, state_dir):
                            remaining.append(item)
                        else:
                            _cleanup_dead_hold_file(item, state_dir)

                    disk_status, removed_any, conflicts = _inspect_overlay_disk(
                        cfg_path,
                        cur_state,
                        target_key=target_key,
                        target_path_str=target_path_str,
                    )
                    orig_meta = cur_state.get("orig") if isinstance(cur_state.get("orig"), dict) else {}
                    orig_file_existed = bool(orig_meta.get("fileExisted"))
                    orig_dir_existed = bool(orig_meta.get("dirExisted"))
                    orig_b64 = orig_meta.get("rawBase64")

                    if disk_status == "unparseable_or_replaced":
                        # Never overwrite or destroy malformed/externally replaced user data.
                        if remaining:
                            cur_state["leases"] = remaining
                            _save_overlay_state(state_path, cur_state)
                        else:
                            state_path.unlink(missing_ok=True)
                            _git_exclude_release(root, target_key, state_dir)
                        return

                    if disk_status == "absent":
                        # User deleted the file while overlay was active: NEVER resurrect it!
                        if remaining:
                            cur_state["leases"] = remaining
                            if isinstance(cur_state.get("lastRendered"), dict):
                                cur_state["lastRendered"]["rawSha256"] = None
                            _save_overlay_state(state_path, cur_state)
                        else:
                            state_path.unlink(missing_ok=True)
                            _git_exclude_release(root, target_key, state_dir)
                        return

                    if remaining:
                        _render_active_leases(cfg_path, cur_state, remaining)
                        _save_overlay_state(state_path, cur_state)
                        return

                    # No active leases remain: restore exact base or preserve user edits cleanly.
                    if disk_status == "unchanged" and not cur_state.get("userModified") and not cur_state.get("userDeleted"):
                        if orig_file_existed and isinstance(orig_b64, str):
                            _atomic_write_bytes(cfg_path, base64.b64decode(orig_b64.encode("ascii")))
                        else:
                            cfg_path.unlink(missing_ok=True)
                            _remove_empty_created_parent(parent_dir, root, orig_dir_existed)
                    elif disk_status == "user_json_dict":
                        base_obj = cur_state.get("baseObj") if isinstance(cur_state.get("baseObj"), dict) else {}
                        if not removed_any:
                            # File no longer contains any provably-injected fields (e.g. replaced by user);
                            # keep user's exact formatting/bytes untouched!
                            pass
                        elif not base_obj and not orig_file_existed and not conflicts:
                            cfg_path.unlink(missing_ok=True)
                            _remove_empty_created_parent(parent_dir, root, orig_dir_existed)
                        else:
                            out_bytes = (json.dumps(base_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                            _atomic_write_bytes(cfg_path, out_bytes)
                    else:
                        # disk_status == "unchanged" but an earlier user edit or delete occurred during overlap
                        base_obj = cur_state.get("baseObj") if isinstance(cur_state.get("baseObj"), dict) else {}
                        if cur_state.get("userDeleted") and not base_obj:
                            cfg_path.unlink(missing_ok=True)
                            _remove_empty_created_parent(parent_dir, root, orig_dir_existed)
                        elif not base_obj and not orig_file_existed:
                            cfg_path.unlink(missing_ok=True)
                            _remove_empty_created_parent(parent_dir, root, orig_dir_existed)
                        else:
                            out_bytes = (json.dumps(base_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                            _atomic_write_bytes(cfg_path, out_bytes)

                    state_path.unlink(missing_ok=True)
                    _git_exclude_release(root, target_key, state_dir)
            except (OSError, TimeoutError):
                _release_local_hold(lease_id)

    return _cleanup


def _prepare_agy_workspace_mcp(
    cwd: str | Path, mcp_bridge_cmd: list[str], mcp_bridge_env: dict[str, str] | None,
) -> Callable[[], None] | None:
    """按 Antigravity 官方文档将 Modot Local MCP 临时注入 `<workspace>/.agents/mcp_config.json`，轮次结束前原样还原并清理。"""
    if not cwd or not mcp_bridge_cmd:
        return None
    patch = {"mcpServers": {"modot": {"command": mcp_bridge_cmd[0], "args": list(mcp_bridge_cmd[1:]), "env": dict(mcp_bridge_env or {})}}}
    return prepare_workspace_json_overlay(cwd, ".agents/mcp_config.json", patch, exclude_patterns=(".agents/mcp_config.json",))


def _agy_acp_local_path(raw_cwd: Any) -> str:
    return normalize_acp_cwd(raw_cwd)


def _agy_acp_list_sessions(exe_path: str, *, cwd: str = "", limit: int = 40, timeout: float = 4.5) -> list[dict[str, Any]] | None:
    """复用统一 ACP 薄底座（JSON-RPC 2.0 `initialize` + `session/list`）列出 AGY 本机会话。"""
    if not exe_path:
        return None
    adp = AgyAdapter()
    return acp_list_sessions(
        adp.acp_list_sessions_argv(exe_path), engine_id="agy", source_tag=adp.ACP_SPEC.list_sessions_source_tag,
        cwd=cwd, limit=limit, timeout=timeout, env=ensure_subprocess_env(exe_path), kill_fn=_kill_process_tree,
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


class AgyAdapter(AcpEngineAdapter):
    """Google Antigravity CLI（基于统一 ACP-First 适配器 + stream-json 兼容回退 + 工作区 `.agents/mcp_config.json`）。"""

    engine_id = "agy"
    ALIASES: tuple[str, ...] = ("antigravity",)
    ACP_SPEC: AcpEngineSpec = AcpEngineSpec(
        acp_args=("acp", "--app-data-dir", "antigravity", "--sandbox", "--disable-telemetry", "--log-file", os.devnull),
        list_sessions_args=("acp", "--app-data-dir", "antigravity", "--disable-telemetry", "--include-default-customizations=false", "--log-file", os.devnull),
        list_sessions_source_tag="agy_acp", step_title_prefix="AGY · ",
        model_selection_mode="session_set_model", auth_probe_mode="cli_subcommand", mcp_injection_mode="workspace_overlay",
        add_dir_flag="--add-dir", add_worktree_common_git_dir=True,
        supports_warm_pool=True, supports_approval_turn=True, supports_session_list=True, legacy_fallback_supported=True,
    )
    capabilities: EngineCapabilities = EngineCapabilities(
        protocol="acp", supports_acp=True, acp_fallback_to_legacy=True,
        supports_acp_approval_turn=True, acp_turn_permission_modes=("ask",),
        warm_pool_kind="stream_json", warm_pool_env_prefix="MODOT_AGY_WARM",
        warm_pool_mcp_fingerprint=True, warm_pool_refresh_mcp_token=True,
        supports_quota_probe=True, supports_account_switch=True,
        prompt_delivery_style="acp", terminal_event_style="nested_status_result",
        has_session_mcp_overlay=True, requires_cwd_probe_refresh=True,
        supports_permission_mode_sync=True, fast_session_count_mode="custom",
    )
    VERSION_ARGS: tuple[str, ...] = ("--version",)
    MIN_CLI_VERSION: tuple[int, ...] = (0, 1, 0)
    FAILURE_RULES: tuple[FailureRule, ...] = (
        failure_rule("agy_version_unsupported", FailureCategory.VERSION_UNSUPPORTED, r"\bunsupported\s+agy\s+(?:cli\s+)?version\b", r"\bunknown\s+(?:flag|option)\s+['\"`]?(?:--output-format|--no-server|--settings)['\"`]?", r"\bagy\s+cli\s+version\s+v?\d+\.\d+(?:\.\d+)?\s+is\s+(?:below|older|unsupported)", reason="AGY CLI 版本过低或不兼容当前参数，请升级官方 AGY CLI"),
        failure_rule("agy_auth_expired", FailureCategory.AUTH_EXPIRED, r"\bagy\s+login\b", r"\bunauthenticated\b", r"\binvalid_grant\b", r"\boauth\s+token\s+(?:has\s+)?expired\b", r"(?:^|\b)401\b.{0,40}(?:unauthorized|unauthenticated|authentication)", reason="AGY CLI 登录态已失效，请运行 agy login 重新完成 Google 授权"),
        failure_rule("agy_quota_exhausted", FailureCategory.QUOTA, r"\bmonthly\s+spending\s+cap\b", r"\bquota_exceeded\b", r"\bweekly\s+bucket\s+(?:depleted|exhausted)\b", r"\busage\s+quota\s+(?:exhausted|depleted)\b", reason="AGY 账户配额或消费上限已耗尽"),
        failure_rule("agy_crash", FailureCategory.CRASH, r"\bfatal\s+error:\s*runtime:", r"\bpanic:\s*runtime\s+error\b", r"\bsegmentation\s+fault\b|\bsigsegv\b|\bsigabrt\b", exit_codes=CRASH_EXIT_CODES, reason="AGY CLI 进程发生致命崩溃"),
        failure_rule("agy_denied_actions", FailureCategory.UNKNOWN, r"\bdenied_actions\b", r"被拒绝执行动作", reason="AGY 在当前权限档位下拒绝执行受限动作（不可重试）"),
        failure_rule("agy_rate_limit", FailureCategory.RATE_LIMIT, r"(?:^|\b)(?:http[/\s]*)?429\b", r"\bresource_exhausted\b", r"\btoo\s+many\s+requests\b|\brate\s+limit\b", reason="AGY 上游触发速率限制（429 / RESOURCE_EXHAUSTED）"),
        failure_rule("agy_transient", FailureCategory.TRANSIENT, r"\bno\s+capacity\s+available\b", r"(?:^|\b)(?:http[/\s]*)?50[234]\b", r"\bstatus\s*[:=]\s*unavailable\b|\bservice\s+unavailable\b", r"\beconnreset\b|\bunexpected\s+eof\b|\bstream\s+interrupted\b", reason="AGY 上游容量或网络连接瞬态波动"),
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
            common_git = _resolve_worktree_common_git_dir(cwd)
            if common_git is not None:
                argv.extend(["--add-dir", str(common_git)])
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

    def prepare_workspace_mcp(
        self, cwd: str | Path, mcp_bridge_cmd: list[str] | None, mcp_bridge_env: dict[str, str] | None = None,
    ) -> Callable[[], None] | None:
        if not cwd or not mcp_bridge_cmd:
            return None
        prep = _ce_attr("_prepare_agy_workspace_mcp", _prepare_agy_workspace_mcp)
        return prep(cwd, mcp_bridge_cmd, mcp_bridge_env)

    def runtime_context_notes(self, *, is_supervised_child: bool = False, cwd: str = "") -> list[str]:
        return ["- 若在首轮启动或切换模型/权限配置后见到内部日志提示 `server restart`，属于 Modot 宿主按会话边界重建隔离 AGY 实例的正常行为，并非异常崩溃；同配置下的连续多轮追问将自动复用会话级常驻暖进程。"]

    def fast_local_sessions_count(self, exe_path: str = "", *, limit: int = 50) -> int:
        if not exe_path:
            return len(self.list_local_sessions(limit=limit, exe_path=""))
        run_cmd = _ce_attr("_run_quick_cmd", _run_quick_cmd)
        rc, out, _ = run_cmd(_wrap_windows_argv([exe_path, "conversations", "list", "--limit", str(max(1, int(limit)))]), exe_path=exe_path, timeout=6.0)
        return len(_parse_agy_conversations_list_text(out, limit=limit)) if (rc == 0 and out.strip()) else 0

    def _parse_legacy_json(self, obj: dict[str, Any]) -> list[dict[str, Any]]:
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
