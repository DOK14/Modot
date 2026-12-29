#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回合前轻量检查点、最后一条用户消息原地撤回、磁盘文件自动回滚、一键撤销撤回与外部 CLI 干净续接。"""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack, contextmanager
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import uuid

from . import event_index as EI
from . import operations as OPS
from . import workbench as W
from .filelock import FileLock, atomic_json, read_text
from .windows_paths import io_path, resolve_path

MAX_CHECKPOINTS = 5
MAX_BACKUPS = 3

GIT_MAX_FILE_BYTES = 20 * 1024 * 1024
GIT_MAX_TOTAL_BYTES = 200 * 1024 * 1024
STREAM_CHUNK_BYTES = 1024 * 1024

FS_MAX_FILE_BYTES = 5 * 1024 * 1024
FS_MAX_TOTAL_BYTES = 100 * 1024 * 1024
FS_MAX_FILES = 15000

STOP_WAIT_TIMEOUT_SEC = 6.0
STOP_POLL_INTERVAL_SEC = 0.08

_GIT_IGNORE_DIRS = frozenset({
    ".git",
    ".agents",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".cache",
    ".next",
    ".nuxt",
})

_FS_IGNORE_DIRS = _GIT_IGNORE_DIRS | frozenset({
    "dist",
    "build",
    "target",
    ".tox",
    ".eggs",
    ".gradle",
    ".idea",
    ".vs",
    "out",
    "coverage",
})

_EPHEMERAL_MCP_PATHS = frozenset({
    ".agents/mcp_config.json",
    ".mcp.json",
    ".cursor/mcp.json",
    ".gemini/settings.json",
    ".qwen/settings.json",
    ".qoder/mcp.json",
})

_RECORD_FILE_RE = re.compile(r"^会话记录(?: \((?:[2-9]|[1-9][0-9]+)\))?\.md$")
_TEMP_RECORD_RE = re.compile(r"^\.modot-record-[A-Za-z0-9_]+\.tmp$")
_HEX_ID_RE = re.compile(r"^[0-9a-fA-F]{8,64}$")

_PRELUDE_ACTS = frozenset({
    "run_config",
    "execution_config",
    "model",
    "model_switch",
    "prep",
    "context_preferences",
})

_IS_WINDOWS = os.name == "nt"
_CASE_INSENSITIVE_PATHS = _IS_WINDOWS or sys.platform == "darwin"
_CREATE_NO_WINDOW = 0x08000000 if _IS_WINDOWS else 0
_UMASK_LOCK = threading.Lock()


def _path_dedup_key(path: Path | str) -> str:
    raw = str(path)
    return raw.casefold() if _CASE_INSENSITIVE_PATHS else raw


def _rel_key(rel: str) -> str:
    norm = _normalize_rel(rel)
    return norm.casefold() if _CASE_INSENSITIVE_PATHS else norm


def _default_posix_mode() -> int:
    with _UMASK_LOCK:
        u = os.umask(0o022)
        os.umask(u)
    return 0o666 & ~u


def _posix_mode_matches(target: Path, expected_mode: int | None, *, git_exec_only: bool = False) -> bool:
    if _IS_WINDOWS or expected_mode is None:
        return True
    try:
        cur_mode = io_path(target).stat().st_mode & 0o777
    except OSError:
        return False
    if git_exec_only:
        return bool(cur_mode & 0o111) == bool(expected_mode & 0o111)
    return cur_mode == (int(expected_mode) & 0o777)


# ---------------------------------------------------------------------------
# 基础工具：路径安全、过滤规则、原子落盘与内容寻址 Blob
# ---------------------------------------------------------------------------


def _blobs_dir(run_dir: Path) -> Path:
    return run_dir / "rewind-blobs"


def _checkpoints_dir(run_dir: Path) -> Path:
    return run_dir / "rewind-checkpoints"


def _backups_dir(run_dir: Path) -> Path:
    return run_dir / "rewind-backups"


def _rewind_history_path(run_dir: Path) -> Path:
    return run_dir / "rewind-history.json"


def _append_rewind_journal(run_dir: Path, entry: dict[str, Any]) -> None:
    """Persist a compact durable rewind record outside pruned backup blobs so derived indexes can always rebuild."""
    jpath = _rewind_history_path(run_dir)
    rewinds: list[dict[str, Any]] = []
    if io_path(jpath).is_file():
        try:
            parsed = json.loads(read_text(jpath))
            if isinstance(parsed, dict) and isinstance(parsed.get("rewinds"), list):
                rewinds = [r for r in parsed["rewinds"] if isinstance(r, dict)]
        except Exception:
            rewinds = []
    rid = str(entry.get("rewindId") or "")
    rewinds = [r for r in rewinds if str(r.get("rewindId") or "") != rid]
    rewinds.append(entry)
    atomic_json(jpath, {"version": 1, "rewinds": rewinds})


def _mark_rewind_journal_undone(
    run_dir: Path,
    rewind_id: str,
    *,
    undone_at: float,
    partial: bool = False,
    conflicts: list[dict[str, Any]] | None = None,
    remaining_applied_paths: list[dict[str, Any]] | None = None,
) -> None:
    jpath = _rewind_history_path(run_dir)
    if not io_path(jpath).is_file():
        return
    try:
        parsed = json.loads(read_text(jpath))
        rewinds = [r for r in (parsed.get("rewinds") or []) if isinstance(r, dict)] if isinstance(parsed, dict) else []
    except Exception:
        return
    changed = False
    for rec in rewinds:
        if str(rec.get("rewindId") or "") != str(rewind_id):
            continue
        rec["undone"] = not partial
        rec["undoPartial"] = bool(partial)
        rec["status"] = "partial_undo" if partial else "undone"
        rec["undoneAt"] = float(undone_at)
        rec["updatedAt"] = float(undone_at)
        if conflicts:
            rec["undoConflicts"] = list(conflicts)
        if remaining_applied_paths is not None:
            rec["remainingAppliedPaths"] = list(remaining_applied_paths)
        elif not partial:
            rec["remainingAppliedPaths"] = []
        changed = True
        break
    if changed:
        atomic_json(jpath, {"version": 1, "rewinds": rewinds})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    target = io_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rw-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
        if not _IS_WINDOWS:
            effective_mode = (int(mode) & 0o777) if mode is not None else _default_posix_mode()
            try:
                os.chmod(tmp_name, effective_mode)
            except OSError:
                pass
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp_name, target)
                break
            except PermissionError as err:
                if (
                    not _IS_WINDOWS
                    or getattr(err, "winerror", None) not in (5, 32, 33)
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.01)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _write_events_bytes_safe(events_path: Path, data: bytes, *, is_truncate: bool = False) -> None:
    """写入/截断 `events.jsonl`；Windows 下若被普通读句柄阻挡 `os.replace`，在核对前缀后降级就地写/截断。"""
    try:
        _atomic_write_bytes(events_path, data)
        return
    except PermissionError as err:
        transient_win = (
            _IS_WINDOWS
            and (getattr(err, "winerror", None) in (5, 32, 33) or err.errno == 13)
        )
        if not transient_win or not io_path(events_path).is_file():
            raise
    target = io_path(events_path)
    with target.open("r+b") as stream:
        if is_truncate:
            prefix = stream.read(len(data))
            if prefix != data:
                raise OSError("events.jsonl 前缀校验不一致，无法安全就地截断")
            stream.seek(len(data))
            stream.truncate(len(data))
        else:
            existing = stream.read()
            if data.startswith(existing):
                stream.seek(len(existing))
                stream.write(data[len(existing):])
            else:
                stream.seek(0)
                stream.write(data)
                stream.truncate(len(data))
        stream.flush()
        try:
            os.fsync(stream.fileno())
        except OSError:
            pass


def _store_blob(run_dir: Path, data: bytes) -> tuple[str, int]:
    """内容去重写入 `<run_dir>/rewind-blobs/<sha256>`，返回 `(sha256, newly_written_bytes)`。"""
    digest = _sha256_bytes(data)
    bdir = _blobs_dir(run_dir)
    dest = bdir / digest
    if io_path(dest).is_file():
        return digest, 0
    _atomic_write_bytes(dest, data)
    return digest, len(data)


def _sha256_file_stream(path: Path) -> tuple[str, int]:
    """按块流式计算文件 SHA-256 与字节长度，避免将大文件整块读入内存。"""
    hasher = hashlib.sha256()
    total = 0
    with io_path(path).open("rb") as stream:
        while True:
            chunk = stream.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _store_blob_from_file(run_dir: Path, src: Path) -> tuple[str, int, int]:
    """按块流式将文件写入 `<run_dir>/rewind-blobs/<sha256>`，返回 `(sha256, size, newly_written_bytes)`。"""
    bdir = _blobs_dir(run_dir)
    io_bdir = io_path(bdir)
    io_bdir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rwblob-", suffix=".tmp", dir=io_bdir)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out_stream, io_path(src).open("rb") as in_stream:
            while True:
                chunk = in_stream.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
                out_stream.write(chunk)
                total += len(chunk)
            out_stream.flush()
            try:
                os.fsync(out_stream.fileno())
            except OSError:
                pass
        digest = hasher.hexdigest()
        dest_path = bdir / digest
        io_dest = io_path(dest_path)
        if io_dest.is_file() and not _is_link_or_junction(dest_path):
            ok_existing, _ = _verify_blob_readable(run_dir, digest, expected_size=total)
            if ok_existing:
                return digest, total, 0
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp_name, io_dest)
                break
            except PermissionError as err:
                if (
                    not _IS_WINDOWS
                    or getattr(err, "winerror", None) not in (5, 32, 33)
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.01)
        return digest, total, total
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _verify_blob_readable(
    run_dir: Path,
    digest: str,
    *,
    expected_size: int | None = None,
) -> tuple[bool, str]:
    """流式校验备份 blob 存在、可读、非符号链接且内容完整（SHA-256 与长度一致）。"""
    if not digest or not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
        return False, "invalid_blob_id"
    blob_path = _blobs_dir(run_dir) / str(digest)
    if _is_link_or_junction(blob_path):
        return False, "blob_is_symlink"
    io_p = io_path(blob_path)
    if not io_p.is_file():
        return False, "blob_missing"
    try:
        actual_digest, actual_size = _sha256_file_stream(blob_path)
    except OSError as exc:
        return False, f"blob_unreadable:{exc}"
    if expected_size is not None and actual_size != int(expected_size):
        return False, f"blob_size_mismatch:{actual_size}!={expected_size}"
    if actual_digest != digest:
        return False, "blob_checksum_mismatch"
    return True, ""


def _atomic_write_from_blob(
    run_dir: Path,
    digest: str,
    target: Path,
    *,
    mode: int | None = None,
    expected_size: int | None = None,
) -> None:
    """按块流式从 `rewind-blobs/<sha256>` 原子写入目标文件，边写边校验 SHA-256 并保留 POSIX 权限位。"""
    if not digest or not re.fullmatch(r"[0-9a-f]{64}", str(digest)):
        raise OSError("非法备份 blob 标识")
    blob_path = _blobs_dir(run_dir) / str(digest)
    if _is_link_or_junction(blob_path) or not io_path(blob_path).is_file():
        raise FileNotFoundError(f"缺少备份文件数据：{digest}")
    io_target = io_path(target)
    io_target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rw-", suffix=".tmp", dir=io_target.parent)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out_stream, io_path(blob_path).open("rb") as in_stream:
            while True:
                chunk = in_stream.read(STREAM_CHUNK_BYTES)
                if not chunk:
                    break
                hasher.update(chunk)
                out_stream.write(chunk)
                total += len(chunk)
            out_stream.flush()
            try:
                os.fsync(out_stream.fileno())
            except OSError:
                pass
        if hasher.hexdigest() != digest:
            raise OSError("备份文件校验和不匹配，已中止恢复")
        if expected_size is not None and total != int(expected_size):
            raise OSError(f"备份文件长度不匹配（{total} != {expected_size}），已中止恢复")
        if not _IS_WINDOWS:
            effective_mode = (int(mode) & 0o777) if mode is not None else _default_posix_mode()
            try:
                os.chmod(tmp_name, effective_mode)
            except OSError:
                pass
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp_name, io_target)
                break
            except PermissionError as err:
                if (
                    not _IS_WINDOWS
                    or getattr(err, "winerror", None) not in (5, 32, 33)
                    or time.monotonic() >= deadline
                ):
                    raise
                time.sleep(0.01)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _capture_path_state(target: Path) -> dict[str, Any]:
    """采集路径当前精确磁盘状态（存在与否、类型、完整 SHA-256、字节长度与适用权限位）。"""
    if _is_link_or_junction(target):
        return {"exists": True, "kind": "symlink", "sha256": None, "size": 0, "mode": None}
    io_t = io_path(target)
    try:
        exists = io_t.exists()
    except NotADirectoryError:
        return {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None}
    except OSError:
        return {"exists": True, "kind": "unreadable", "sha256": None, "size": 0, "mode": None}
    if not exists:
        return {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None}
    try:
        st = io_t.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None}
    except OSError:
        return {"exists": True, "kind": "unreadable", "sha256": None, "size": 0, "mode": None}
    file_mode = int(st.st_mode) & 0o777
    if io_t.is_dir():
        return {"exists": True, "kind": "dir", "sha256": None, "size": 0, "mode": file_mode}
    if io_t.is_file():
        try:
            digest, size = _sha256_file_stream(target)
        except OSError:
            return {"exists": True, "kind": "unreadable", "sha256": None, "size": int(st.st_size), "mode": file_mode}
        return {"exists": True, "kind": "file", "sha256": digest, "size": size, "mode": file_mode}
    return {"exists": True, "kind": "other", "sha256": None, "size": 0, "mode": file_mode}


def _path_state_matches(
    current: dict[str, Any],
    expected: dict[str, Any],
    *,
    git_exec_only: bool = False,
) -> tuple[bool, str]:
    """严格比对当前磁盘状态与预期状态（存在与否、类型、长度、完整 SHA-256 及 POSIX 权限位）。"""
    cur_exists = bool(current.get("exists"))
    exp_exists = bool(expected.get("exists"))
    if cur_exists != exp_exists:
        return False, "path_recreated" if cur_exists else "path_deleted"
    cur_kind = str(current.get("kind") or ("absent" if not cur_exists else "other"))
    exp_kind = str(expected.get("kind") or ("absent" if not exp_exists else "other"))
    if cur_kind != exp_kind:
        return False, f"kind_changed:{exp_kind}->{cur_kind}"
    if exp_kind == "file":
        exp_size = expected.get("size")
        if exp_size is not None and int(current.get("size", -1)) != int(exp_size):
            return False, "content_modified"
        exp_sha = expected.get("sha256")
        if exp_sha and current.get("sha256") != exp_sha:
            return False, "content_modified"
        if not _IS_WINDOWS:
            exp_mode = expected.get("mode")
            cur_mode = current.get("mode")
            if exp_mode is not None and cur_mode is not None:
                if git_exec_only:
                    if bool(int(cur_mode) & 0o111) != bool(int(exp_mode) & 0o111):
                        return False, "mode_changed"
                elif (int(cur_mode) & 0o777) != (int(exp_mode) & 0o777):
                    return False, "mode_changed"
    return True, ""


def _load_blob(run_dir: Path, digest: str) -> bytes | None:
    if not digest or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    p = io_path(_blobs_dir(run_dir) / digest)
    if not p.is_file():
        return None
    try:
        return p.read_bytes()
    except OSError:
        return None


def _normalize_rel(rel: str) -> str:
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _is_ephemeral_mcp_file(root: Path, rel: str, raw: bytes | None = None) -> bool:
    norm = _normalize_rel(rel).lower()
    if norm not in _EPHEMERAL_MCP_PATHS:
        return False
    if norm == ".agents/mcp_config.json":
        return True
    if isinstance(raw, bytes) and (
        (b"MODOT_MCP_TOKEN" in raw and (b"loop.modot_mcp_server" in raw or b"mcp-server" in raw))
        or b'"_modotEphemeral"' in raw
    ):
        return True
    try:
        from .engines.workspace_diff import _is_modot_ephemeral_agy_mcp

        if _is_modot_ephemeral_agy_mcp(root, norm, a_raw=raw):
            return True
    except Exception:
        pass
    try:
        p = io_path(root / norm)
        if p.is_file() and p.stat().st_size <= 64 * 1024:
            txt = p.read_text(encoding="utf-8", errors="replace")
            if ("MODOT_MCP_TOKEN" in txt and ("loop.modot_mcp_server" in txt or "mcp-server" in txt)) or '"_modotEphemeral"' in txt:
                return True
    except OSError:
        pass
    return False


def _should_ignore_rel(root: Path, rel: str, *, is_git: bool, raw: bytes | None = None) -> bool:
    norm = _normalize_rel(rel)
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return True
    ignore_dirs = _GIT_IGNORE_DIRS if is_git else _FS_IGNORE_DIRS
    if any(p in ignore_dirs for p in parts[:-1]):
        return True
    if parts[0] in ignore_dirs:
        return True
    if len(parts) == 1 and (_RECORD_FILE_RE.match(parts[0]) or _TEMP_RECORD_RE.match(parts[0])):
        return True
    if _is_ephemeral_mcp_file(root, norm, raw=raw):
        return True
    return False


def _is_link_or_junction(path: Path) -> bool:
    """检测符号链接与 Windows NTFS 目录联接（Junction），防止穿越工作区边界。"""
    p = io_path(path)
    try:
        if p.is_symlink():
            return True
    except NotADirectoryError:
        return False
    except OSError:
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(p):
                return True
        except NotADirectoryError:
            return False
        except OSError:
            return True
    return False


def _safe_target_path(root: Path, rel: str) -> Path | None:
    """校验相对路径无目录穿越且不逃逸出工作区根（禁止通过符号链接或 NTFS 目录联接写越界路径）。"""
    norm = str(rel or "").replace("\\", "/")
    if not norm or norm.startswith("/") or "\x00" in norm:
        return None
    rel_path = Path(norm)
    if rel_path.is_absolute() or any(part in ("..", "") for part in rel_path.parts):
        return None
    if any(part.lower() == ".git" for part in rel_path.parts):
        return None
    root_resolved = resolve_path(root)
    candidate = root_resolved / rel_path
    # 逐级检查已存在的父目录和目标，拒绝任意符号链接与 NTFS 目录联接；
    # 若父路径段被普通文件占位（目录→文件同名替换），停止向下 lstat，由两阶段回滚先删占位文件。
    cur = root_resolved
    blocked_by_file = False
    parts = rel_path.parts
    for idx, part in enumerate(parts):
        cur = cur / part
        if _is_link_or_junction(cur):
            return None
        if idx < len(parts) - 1:
            try:
                if io_path(cur).is_file():
                    blocked_by_file = True
                    break
            except OSError:
                pass
    try:
        resolved = resolve_path(candidate)
    except NotADirectoryError:
        if not blocked_by_file:
            return None
        resolved = candidate
    except OSError:
        return None
    if not resolved.is_relative_to(root_resolved):
        return None
    return resolved


def _prune_empty_parents(path: Path, stop_root: Path) -> None:
    root_resolved = resolve_path(stop_root)
    cur = path.parent
    while cur != root_resolved and cur.is_relative_to(root_resolved):
        if _is_link_or_junction(cur):
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _git_run(root: Path, *args: str, timeout: float = 15.0) -> tuple[int, bytes, bytes]:
    exe = W.git_exe()
    if not exe:
        return -1, b"", b"git unavailable"
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.run(
            [exe, "--no-optional-locks", "-c", "core.longpaths=true", "-c", "core.quotepath=false", "-C", str(root), *args],
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=_CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout or b"", proc.stderr or b""
    except Exception as exc:
        return -1, b"", str(exc).encode("utf-8", errors="replace")


def _is_git_repo_root(root: Path) -> bool:
    if not (io_path(root / ".git").exists()):
        return False
    if not W.git_exe():
        return False
    rc, out, _ = _git_run(root, "rev-parse", "--is-inside-work-tree")
    return rc == 0 and out.decode("utf-8", errors="replace").strip().lower() == "true"


def _git_current_branch(root: Path) -> str:
    """返回当前分支短名；分离头状态返回 `"HEAD"`。"""
    rc, out, _ = _git_run(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc == 0:
        name = out.decode("utf-8", errors="replace").strip()
        if name:
            return name
    return "HEAD"


def _git_ls_tree_entry(root: Path, rev: str, rel: str) -> tuple[str, str] | None:
    """用 `git ls-tree -z <rev> -- <rel>` 精确核对条目 mode 与对象类型（blob/tree/commit）。"""
    if not rev:
        return None
    norm_rel = _normalize_rel(rel).rstrip("/")
    if not norm_rel:
        return None
    rc, out, _ = _git_run(root, "ls-tree", "-z", rev, "--", norm_rel)
    if rc != 0 or not out:
        return None
    for rec in out.split(b"\0"):
        if not rec or b"\t" not in rec:
            continue
        header_b, path_b = rec.split(b"\t", 1)
        entry_path = _normalize_rel(path_b.decode("utf-8", errors="replace")).rstrip("/")
        if entry_path != norm_rel:
            continue
        parts = header_b.decode("ascii", errors="replace").split()
        if len(parts) >= 2:
            return parts[0], parts[1]
    return None


def _git_read_blob_worktree_bytes(root: Path, rev: str, rel: str) -> bytes | None:
    """以工作树过滤器（保留 Windows core.autocrlf CRLF）只读导出 blob，失败时回退 `git show`。"""
    rc, out, _ = _git_run(root, "cat-file", "--filters", f"{rev}:{rel}")
    if rc == 0:
        return out
    rc2, out2, _ = _git_run(root, "show", f"{rev}:{rel}")
    if rc2 == 0:
        return out2
    return None


def _parse_git_status_z(raw: bytes) -> dict[str, str]:
    """解析 `git status --porcelain=v1 -uall -z` 输出，返回 `{rel_posix: XY}`。"""
    entries: dict[str, str] = {}
    tokens = raw.split(b"\0")
    idx = 0
    while idx < len(tokens):
        rec = tokens[idx]
        idx += 1
        if len(rec) < 4:
            continue
        xy = rec[:2].decode("ascii", errors="replace")
        rel = rec[3:].decode("utf-8", errors="replace").replace("\\", "/")
        if rel:
            entries[rel] = xy
        if (xy[0] in ("R", "C") or xy[1] in ("R", "C")) and idx < len(tokens):
            old_rel = tokens[idx].decode("utf-8", errors="replace").replace("\\", "/")
            idx += 1
            if old_rel and old_rel not in entries:
                entries[old_rel] = xy
    return entries


# ---------------------------------------------------------------------------
# 工作区解析（供 run-task.py 捕获检查点）
# ---------------------------------------------------------------------------


def resolve_turn_workspaces(
    run_dir: Path | str,
    work_root: Path | str | None = None,
    bound_thread: dict[str, Any] | None = None,
) -> list[str]:
    """解析本轮涉及的可写工作区目录列表（按真实路径去重，自动覆盖项目 worktree 与独立工作目录）。"""
    run_path = Path(run_dir)
    conv_id = (bound_thread or {}).get("id") or run_path.name
    candidates: list[Path] = []

    try:
        from . import projects as _PRJ

        if conv_id and (W.registry().get("threads") or {}).get(conv_id):
            sc = _PRJ.scope(conv_id)
            for item in sc.get("resources") or []:
                if isinstance(item, dict) and item.get("kind") == "code" and item.get("path"):
                    candidates.append(Path(item["path"]))
    except Exception:
        pass

    if isinstance(bound_thread, dict):
        wr = bound_thread.get("workResource")
        if isinstance(wr, dict) and wr.get("path"):
            candidates.append(Path(wr["path"]))

    # 若无显式代码工作区，或 work_root 不是内部空对话容器目录，则纳入 work_root（及 session.json.cwd）
    internal_convs: Path | None = None
    try:
        internal_convs = resolve_path(W.home() / "conversations")
    except Exception:
        internal_convs = None

    fallback_roots: list[Path] = []
    if work_root:
        fallback_roots.append(Path(work_root))
    session_file = run_path / "session.json"
    if session_file.is_file():
        try:
            st = json.loads(read_text(session_file))
            if isinstance(st, dict) and st.get("cwd"):
                fallback_roots.append(Path(st["cwd"]))
        except Exception:
            pass

    for fr in fallback_roots:
        try:
            res = resolve_path(fr)
        except OSError:
            continue
        if not io_path(res).is_dir():
            continue
        is_internal_conv = bool(internal_convs and res.is_relative_to(internal_convs))
        if not is_internal_conv or not candidates:
            candidates.append(res)

    seen: set[str] = set()
    result: list[str] = []
    run_resolved: Path | None = None
    try:
        run_resolved = resolve_path(run_path)
    except OSError:
        run_resolved = None

    for cand in candidates:
        try:
            res = resolve_path(cand)
        except OSError:
            continue
        if not io_path(res).is_dir():
            continue
        if run_resolved is not None and res == run_resolved:
            continue
        key = _path_dedup_key(res)
        if key not in seen:
            seen.add(key)
            result.append(str(res))
    return result


# ---------------------------------------------------------------------------
# 1. 回合前自动检查点捕获与保留/孤立 Blob 回收
# ---------------------------------------------------------------------------


def _capture_git_workspace(run_dir: Path, root: Path) -> dict[str, Any]:
    rc_h, head_b, _ = _git_run(root, "rev-parse", "--verify", "HEAD")
    before_head = head_b.decode("utf-8", errors="replace").strip() if rc_h == 0 else ""
    before_branch = _git_current_branch(root)

    rc_s, st_b, _ = _git_run(root, "status", "--porcelain=v1", "-uall", "-z")
    dirty_map = _parse_git_status_z(st_b) if rc_s == 0 else {}

    before_dirty: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    total_stored = 0

    for rel in sorted(dirty_map.keys()):
        xy = dirty_map[rel]
        if _should_ignore_rel(root, rel, is_git=True):
            continue
        target = _safe_target_path(root, rel)
        if target is None:
            continue
        io_t = io_path(target)
        if not io_t.exists():
            before_dirty[rel] = {"exists": False, "status": xy}
            continue
        if not io_t.is_file():
            continue
        try:
            st = io_t.stat()
        except OSError:
            continue
        size = int(st.st_size)
        file_mode = int(st.st_mode) & 0o777
        if size > GIT_MAX_FILE_BYTES:
            before_dirty[rel] = {
                "exists": True,
                "status": xy,
                "size": size,
                "mode": file_mode,
                "skipped": True,
                "reason": "file_too_large",
            }
            skipped.append({"path": rel, "reason": "file_too_large", "size": size})
            continue
        try:
            raw = io_t.read_bytes()
        except OSError:
            before_dirty[rel] = {
                "exists": True,
                "status": xy,
                "size": size,
                "mode": file_mode,
                "skipped": True,
                "reason": "read_error",
            }
            skipped.append({"path": rel, "reason": "read_error", "size": size})
            continue
        if _is_ephemeral_mcp_file(root, rel, raw=raw):
            continue
        digest = _sha256_bytes(raw)
        already_cached = io_path(_blobs_dir(run_dir) / digest).is_file()
        if not already_cached and total_stored + len(raw) > GIT_MAX_TOTAL_BYTES:
            before_dirty[rel] = {
                "exists": True,
                "status": xy,
                "size": len(raw),
                "mode": file_mode,
                "sha256": digest,
                "skipped": True,
                "reason": "total_budget_exceeded",
            }
            skipped.append({"path": rel, "reason": "total_budget_exceeded", "size": len(raw)})
            continue
        blob_id, written = _store_blob(run_dir, raw)
        total_stored += written
        before_dirty[rel] = {
            "exists": True,
            "status": xy,
            "size": len(raw),
            "mode": file_mode,
            "sha256": digest,
            "blob": blob_id,
        }

    return {
        "root": str(resolve_path(root)),
        "mode": "git",
        "beforeHead": before_head,
        "beforeBranch": before_branch,
        "beforeDirty": before_dirty,
        "skipped": skipped,
    }


def _excluded_subdirs_for_fs(root: Path, run_dir: Path) -> set[Path]:
    excluded: set[Path] = set()
    root_res = resolve_path(root)
    for candidate in (run_dir, W.P.data_root() / "runs"):
        try:
            cand_res = resolve_path(candidate)
            if cand_res != root_res and cand_res.is_relative_to(root_res):
                excluded.add(cand_res)
        except OSError:
            pass
    return excluded


def _walk_fs_files(root: Path, run_dir: Path) -> tuple[dict[str, Path], bool]:
    root_res = resolve_path(root)
    excluded = _excluded_subdirs_for_fs(root_res, run_dir)
    found: dict[str, Path] = {}
    truncated = False
    count = 0

    for base, dirs, names in os.walk(str(root_res), followlinks=False):
        base_path = Path(base)
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            if dname in _FS_IGNORE_DIRS:
                continue
            full_d = base_path / dname
            try:
                if _is_link_or_junction(full_d):
                    continue
                d_res = resolve_path(full_d)
                if not d_res.is_relative_to(root_res):
                    continue
                if any(d_res == ex or d_res.is_relative_to(ex) for ex in excluded):
                    continue
            except OSError:
                continue
            kept_dirs.append(dname)
        dirs[:] = kept_dirs

        for fname in sorted(names):
            full_f = base_path / fname
            try:
                if _is_link_or_junction(full_f):
                    continue
                rel = full_f.relative_to(root_res).as_posix()
            except (OSError, ValueError):
                continue
            if _should_ignore_rel(root_res, rel, is_git=False):
                continue
            count += 1
            if count > FS_MAX_FILES:
                truncated = True
                return found, truncated
            found[rel] = full_f
    return found, truncated


def _capture_fs_workspace(run_dir: Path, root: Path) -> dict[str, Any]:
    root_res = resolve_path(root)
    found, truncated = _walk_fs_files(root_res, run_dir)
    files: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    total_stored = 0

    for rel, full_f in found.items():
        io_f = io_path(full_f)
        try:
            st = io_f.stat()
        except OSError:
            continue
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        file_mode = int(st.st_mode) & 0o777
        if size > FS_MAX_FILE_BYTES:
            files[rel] = {
                "size": size,
                "mtimeNs": mtime_ns,
                "mode": file_mode,
                "skipped": True,
                "reason": "file_too_large",
            }
            skipped.append({"path": rel, "reason": "file_too_large", "size": size})
            continue
        try:
            raw = io_f.read_bytes()
        except OSError:
            files[rel] = {
                "size": size,
                "mtimeNs": mtime_ns,
                "mode": file_mode,
                "skipped": True,
                "reason": "read_error",
            }
            skipped.append({"path": rel, "reason": "read_error", "size": size})
            continue
        if _is_ephemeral_mcp_file(root_res, rel, raw=raw):
            continue
        digest = _sha256_bytes(raw)
        already_cached = io_path(_blobs_dir(run_dir) / digest).is_file()
        if not already_cached and total_stored + len(raw) > FS_MAX_TOTAL_BYTES:
            files[rel] = {
                "size": len(raw),
                "mtimeNs": mtime_ns,
                "mode": file_mode,
                "sha256": digest,
                "skipped": True,
                "reason": "total_budget_exceeded",
            }
            skipped.append({"path": rel, "reason": "total_budget_exceeded", "size": len(raw)})
            continue
        blob_id, written = _store_blob(run_dir, raw)
        total_stored += written
        files[rel] = {
            "size": len(raw),
            "mtimeNs": mtime_ns,
            "mode": file_mode,
            "sha256": digest,
            "blob": blob_id,
        }

    return {
        "root": str(root_res),
        "mode": "fs",
        "files": files,
        "truncated": truncated,
        "skipped": skipped,
    }


def _collect_referenced_blobs(run_dir: Path) -> set[str]:
    refs: set[str] = set()
    cp_dir = _checkpoints_dir(run_dir)
    if cp_dir.is_dir():
        for cp_file in cp_dir.glob("*.json"):
            try:
                data = json.loads(read_text(cp_file))
            except Exception:
                continue
            if not isinstance(data, dict):
                continue
            sb = data.get("sessionBlob")
            if isinstance(sb, str) and sb:
                refs.add(sb)
            for ws in data.get("workspaces") or []:
                if not isinstance(ws, dict):
                    continue
                for entry in (ws.get("beforeDirty") or {}).values():
                    if isinstance(entry, dict) and isinstance(entry.get("blob"), str):
                        refs.add(entry["blob"])
                for entry in (ws.get("files") or {}).values():
                    if isinstance(entry, dict) and isinstance(entry.get("blob"), str):
                        refs.add(entry["blob"])

    bk_dir = _backups_dir(run_dir)
    if bk_dir.is_dir():
        for manifest_path in bk_dir.glob("*/manifest.json"):
            try:
                manifest = json.loads(read_text(manifest_path))
            except Exception:
                continue
            if not isinstance(manifest, dict):
                continue
            for list_key in ("fileChanges", "plannedFileChanges", "appliedFileChanges"):
                for ws_rec in manifest.get(list_key) or []:
                    if not isinstance(ws_rec, dict):
                        continue
                    for entry in ws_rec.get("entries") or []:
                        if isinstance(entry, dict) and isinstance(entry.get("afterBlob"), str):
                            refs.add(entry["afterBlob"])
    return refs


def _gc_orphan_blobs(run_dir: Path) -> int:
    bdir = _blobs_dir(run_dir)
    if not bdir.is_dir():
        return 0
    keep = _collect_referenced_blobs(run_dir)
    removed = 0
    for item in bdir.iterdir():
        if not item.is_file():
            continue
        if item.name not in keep:
            try:
                item.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _prune_checkpoints(run_dir: Path, keep: int = MAX_CHECKPOINTS) -> None:
    cp_dir = _checkpoints_dir(run_dir)
    if not cp_dir.is_dir():
        return
    rows: list[tuple[float, Path]] = []
    for p in cp_dir.glob("*.json"):
        created = 0.0
        try:
            data = json.loads(read_text(p))
            created = float(data.get("createdAt") or p.stat().st_mtime)
        except Exception:
            try:
                created = p.stat().st_mtime
            except OSError:
                created = 0.0
        rows.append((created, p))
    rows.sort(key=lambda pair: (pair[0], pair[1].name))
    for _, old_path in rows[:-keep] if len(rows) > keep else ():
        try:
            old_path.unlink()
        except OSError:
            pass
    _gc_orphan_blobs(run_dir)


def _prune_backups(run_dir: Path, keep: int = MAX_BACKUPS) -> None:
    bk_dir = _backups_dir(run_dir)
    if not bk_dir.is_dir():
        return
    rows: list[tuple[float, Path]] = []
    for sub in bk_dir.iterdir():
        if not sub.is_dir():
            continue
        created = 0.0
        mf = sub / "manifest.json"
        if mf.is_file():
            try:
                created = float(json.loads(read_text(mf)).get("createdAt") or sub.stat().st_mtime)
            except Exception:
                try:
                    created = sub.stat().st_mtime
                except OSError:
                    created = 0.0
        else:
            try:
                created = sub.stat().st_mtime
            except OSError:
                created = 0.0
        rows.append((created, sub))
    rows.sort(key=lambda pair: (pair[0], pair[1].name))
    for _, old_sub in rows[:-keep] if len(rows) > keep else ():
        try:
            shutil.rmtree(old_sub, ignore_errors=True)
        except OSError:
            pass
    _gc_orphan_blobs(run_dir)


def capture_turn_checkpoint(
    run_dir: Path | str,
    run_id: str,
    workspaces: list[str | Path] | tuple[str | Path, ...] | None = None,
    *,
    session_path: Path | str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """在回合执行（任何写工具或外部 CLI 启动）前捕获完整轻量检查点。"""
    rdir = Path(run_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    rid = str(run_id or "").strip() or uuid.uuid4().hex
    sp = Path(session_path) if session_path is not None else (rdir / "session.json")
    ev_path = rdir / "events.jsonl"

    with FileLock(rdir / "rewind.lock"):
        events_exists = io_path(ev_path).is_file()
        events_offset = int(io_path(ev_path).stat().st_size) if events_exists else 0

        has_session = False
        session_blob: str | None = None
        if io_path(sp).is_file():
            try:
                sess_bytes = io_path(sp).read_bytes()
                session_blob, _ = _store_blob(rdir, sess_bytes)
                has_session = True
            except OSError:
                has_session = False

        ws_records: list[dict[str, Any]] = []
        seen_roots: set[str] = set()
        for raw_ws in workspaces or ():
            if not raw_ws:
                continue
            try:
                ws_root = resolve_path(Path(raw_ws))
            except OSError:
                continue
            if not io_path(ws_root).is_dir():
                continue
            key = _path_dedup_key(ws_root)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            if _is_git_repo_root(ws_root):
                ws_records.append(_capture_git_workspace(rdir, ws_root))
            else:
                ws_records.append(_capture_fs_workspace(rdir, ws_root))

        now = time.time()
        checkpoint = {
            "version": 1,
            "runId": rid,
            "conversationId": str(conversation_id or rdir.name),
            "createdAt": now,
            "eventsExists": events_exists,
            "eventsOffset": events_offset,
            "hasSessionSnapshot": has_session,
            "sessionBlob": session_blob,
            "workspaces": ws_records,
        }
        cp_dir = _checkpoints_dir(rdir)
        cp_dir.mkdir(parents=True, exist_ok=True)
        safe_rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", rid)[:80]
        atomic_json(cp_dir / f"{safe_rid}.json", checkpoint)
        _prune_checkpoints(rdir, keep=MAX_CHECKPOINTS)
        return checkpoint


def load_turn_checkpoint(run_dir: Path | str, run_id: str) -> dict[str, Any] | None:
    rdir = Path(run_dir)
    rid = str(run_id or "").strip()
    if not rid:
        return None
    cp_dir = _checkpoints_dir(rdir)
    if not cp_dir.is_dir():
        return None
    safe_rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", rid)[:80]
    direct = cp_dir / f"{safe_rid}.json"
    if io_path(direct).is_file():
        try:
            data = json.loads(read_text(direct))
            if isinstance(data, dict) and data.get("runId") == rid:
                return data
        except Exception:
            pass
    for p in cp_dir.glob("*.json"):
        try:
            data = json.loads(read_text(p))
            if isinstance(data, dict) and data.get("runId") == rid:
                return data
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 事件流解析与干净历史提取（供撤回定位、无检查点 session 重建、外部 CLI 干净续接）
# ---------------------------------------------------------------------------


def _scan_event_lines(events_path: Path) -> list[tuple[int, int, dict[str, Any] | None]]:
    if not io_path(events_path).is_file():
        return []
    rows: list[tuple[int, int, dict[str, Any] | None]] = []
    with io_path(events_path).open("rb") as stream:
        while True:
            pos = stream.tell()
            line = stream.readline()
            if not line:
                break
            parsed: dict[str, Any] | None = None
            stripped = line.strip()
            if stripped:
                try:
                    val = json.loads(stripped)
                    if isinstance(val, dict):
                        parsed = val
                except Exception:
                    parsed = None
            rows.append((pos, len(line), parsed))
    return rows


def _is_top_level_user(row: dict[str, Any] | None) -> bool:
    return (
        isinstance(row, dict)
        and row.get("act") == "user"
        and not row.get("agent_id")
        and not row.get("childId")
    )


def _locate_last_user_turn(events_path: Path) -> dict[str, Any] | None:
    """定位 `events.jsonl` 中最后一轮顶层用户消息及其前导同 `run_id` 配置行起始偏移。"""
    lines = _scan_event_lines(events_path)
    user_indices = [idx for idx, (_, _, row) in enumerate(lines) if _is_top_level_user(row)]
    if not user_indices:
        return None

    last_idx = user_indices[-1]
    user_pos, _, user_row = lines[last_idx]
    assert isinstance(user_row, dict)

    rewound_run_id = str(user_row.get("run_id") or "").strip()
    cut_idx = last_idx

    # 回溯紧邻在该 user 之前、属于同一 run_id 的前导配置/模型行，避免留下孤立 run_config/execution_config
    j = last_idx - 1
    while j >= 0:
        _, _, prev_row = lines[j]
        if not isinstance(prev_row, dict):
            break
        if prev_row.get("agent_id") or prev_row.get("childId"):
            break
        prev_act = str(prev_row.get("act") or "")
        prev_rid = str(prev_row.get("run_id") or "").strip()
        if rewound_run_id:
            if prev_rid == rewound_run_id and prev_act in _PRELUDE_ACTS:
                cut_idx = j
                j -= 1
                continue
        else:
            if not prev_rid and prev_act in _PRELUDE_ACTS:
                cut_idx = j
                j -= 1
                continue
        break

    cut_offset = lines[cut_idx][0]

    # 识别该轮次使用的外部 CLI 引擎（若存在）
    rewound_engine = ""
    for k in range(cut_idx, len(lines)):
        _, _, r = lines[k]
        if not isinstance(r, dict):
            continue
        if rewound_run_id and str(r.get("run_id") or "").strip() != rewound_run_id:
            continue
        if r.get("act") == "run_config" and r.get("crew") == "cli" and r.get("engine"):
            rewound_engine = str(r["engine"]).strip().lower()
            break

    full_text = user_row.get("recordText")
    if not isinstance(full_text, str) or not full_text:
        full_text = str(user_row.get("text") or "")
    raw_atts = user_row.get("attachments")
    attachments = copy.deepcopy(raw_atts) if isinstance(raw_atts, list) else []

    return {
        "cutOffset": cut_offset,
        "userOffset": user_pos,
        "runId": rewound_run_id,
        "rewoundEngine": rewound_engine,
        "restoredText": full_text,
        "restoredAttachments": attachments,
        "remainingTurns": len(user_indices) - 1,
        "userEvent": user_row,
    }


def _normalize_excluded_run_ids(exclude_run_id: str | Iterable[str] | None) -> set[str]:
    if not exclude_run_id:
        return set()
    if isinstance(exclude_run_id, str):
        val = exclude_run_id.strip()
        return {val} if val else set()
    out: set[str] = set()
    for item in exclude_run_id:
        val = str(item or "").strip()
        if val:
            out.add(val)
    return out


def extract_clean_turns_from_events(
    events_path: Path | str,
    *,
    exclude_run_id: str | Iterable[str] = "",
) -> list[dict[str, Any]]:
    """从 `events.jsonl` 提取干净的顶层对话轮次列表 `[{role, text, runId, engine}]`。"""
    p = Path(events_path)
    lines = _scan_event_lines(p)
    if not lines:
        return []

    ex_rids = _normalize_excluded_run_ids(exclude_run_id)
    run_engines: dict[str, str] = {}
    items: list[dict[str, Any]] = []

    for _, _, row in lines:
        if not isinstance(row, dict):
            continue
        if row.get("agent_id") or row.get("childId"):
            continue
        rid = str(row.get("run_id") or "").strip()
        if ex_rids and rid in ex_rids:
            continue
        act = str(row.get("act") or "")
        if act == "run_config" and rid and row.get("crew") == "cli" and row.get("engine"):
            run_engines[rid] = f"cli:{str(row['engine']).strip().lower()}"
        elif act == "user":
            txt = row.get("recordText") if isinstance(row.get("recordText"), str) and row.get("recordText") else str(row.get("text") or "")
            txt = txt.strip()
            if not txt:
                atts = row.get("attachments")
                if isinstance(atts, list) and atts:
                    names = [str(a.get("name") or "").strip() for a in atts if isinstance(a, dict) and str(a.get("name") or "").strip()]
                    if names:
                        txt = f"[附件：{'、'.join(names[:5])}]"
            if txt:
                items.append({
                    "role": "user",
                    "text": txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
        elif act == "say":
            if row.get("toolPreludeFallback"):
                continue
            txt = str(row.get("text") or "").strip()
            if not txt:
                continue
            if txt.startswith("外部引擎 `") and "执行未完成" in txt:
                continue
            # 同一 run 的多个 say 仅保留/合并最新一条正式回复，避免重复堆叠
            if items and items[-1]["role"] == "assistant" and items[-1]["runId"] == rid and rid:
                items[-1]["text"] = txt
            else:
                items.append({
                    "role": "assistant",
                    "text": txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
        elif act == "ask_human":
            q_txt = str(row.get("question") or row.get("text") or "").strip()
            if q_txt:
                items.append({
                    "role": "assistant",
                    "text": q_txt,
                    "runId": rid,
                    "engine": run_engines.get(rid, ""),
                })
    return items


def build_clean_cli_continuation_context(
    run_dir: Path | str,
    prior_msgs: list[dict[str, Any]] | None = None,
    *,
    exclude_run_id: str | Iterable[str] = "",
    after_rewind: bool = False,
    max_chars: int = 6000,
) -> str:
    """将剩余干净历史轮次（1..N-1）整理为简洁前序对话上下文，供外部 CLI 新会话干净续接。"""
    rdir = Path(run_dir)
    turns = extract_clean_turns_from_events(rdir / "events.jsonl", exclude_run_id=exclude_run_id)

    # 若 events.jsonl 没有提取到（如极简测试只写了 prior_msgs），回退读取 prior_msgs
    if not turns and prior_msgs:
        for m in prior_msgs:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "").strip().lower()
            if role not in {"user", "assistant"}:
                continue
            raw_c = m.get("content")
            if isinstance(raw_c, list):
                txt = "\n".join(
                    str(part.get("text") or "")
                    for part in raw_c
                    if isinstance(part, dict) and part.get("type") == "text"
                ).strip()
            else:
                txt = str(raw_c or "").strip()
            if not txt or (role == "user" and txt.startswith("[context-update:")):
                continue
            turns.append({
                "role": role,
                "text": txt,
                "runId": "",
                "engine": str(m.get("engine") or ""),
            })

    if not turns:
        return ""

    user_turn_count = sum(1 for t in turns if t["role"] == "user")
    selected: list[str] = []
    total_chars = 0
    for item in reversed(turns):
        role_cn = "用户" if item["role"] == "user" else "助手"
        budget = 1600 if len(selected) < 4 else 700
        body = item["text"]
        snippet = body if len(body) <= budget else (body[:budget] + "…(已截断)")
        entry = f"- [{role_cn}] {snippet}"
        if (total_chars + len(entry) > max_chars or len(selected) >= 16) and selected:
            break
        selected.append(entry)
        total_chars += len(entry)
    selected.reverse()

    if not selected:
        return ""

    if after_rewind:
        header = (
            f"[撤回后干净上下文续接 — 此前已保留的 {user_turn_count} 轮有效对话"
            "（被撤回的轮次已彻底移除，请仅基于以下历史与当前磁盘状态继续）]"
        )
    else:
        header = f"[会话前序历史续接 — 本会话已有 {user_turn_count} 轮对话摘要]"
    return header + "\n" + "\n".join(selected)


def clear_cli_rewind_context_flag(run_dir: Path | str, conversation_id: str | None = None) -> None:
    """在外部 CLI 新会话启动后清除 `cliRewindNeedsContext` 标志。"""
    rdir = Path(run_dir)
    cid = str(conversation_id or rdir.name).strip()
    if cid:
        try:
            def _clear_reg(data):
                th = (data.get("threads") or {}).get(cid)
                if isinstance(th, dict):
                    th.pop("cliRewindNeedsContext", None)

            W.change_registry(_clear_reg)
        except Exception:
            pass
    sp = rdir / "session.json"
    if io_path(sp).is_file():
        try:
            with FileLock(rdir / "runtime.lock"), FileLock(rdir / "state.lock"):
                st = json.loads(read_text(sp))
                if isinstance(st, dict) and st.get("cliRewindNeedsContext"):
                    st.pop("cliRewindNeedsContext", None)
                    atomic_json(sp, st)
        except Exception:
            pass


def _rebuild_session_from_events(run_dir: Path, existing_session: dict[str, Any], remaining_turns: int) -> dict[str, Any]:
    """老历史轮次无检查点时，根据截断后剩余 `events.jsonl` 重建干净的 `session.json`（绝不残留被撤回轮次）。"""
    base: dict[str, Any] = {}
    for k in ("id", "created", "cwd", "out", "effective_policy", "model", "profile", "contract", "round", "job", "engineBinding"):
        if k in existing_session:
            base[k] = copy.deepcopy(existing_session[k])
    base.setdefault("id", run_dir.name)

    if remaining_turns <= 0:
        base.update({
            "run_id": "",
            "status": "idle",
            "why": "",
            "final": "",
            "task": "",
            "msgs": [],
            "public_reply_persisted": False,
        })
        return base

    turns = extract_clean_turns_from_events(run_dir / "events.jsonl")
    msgs: list[dict[str, Any]] = []
    last_user_text = ""
    last_assistant_text = ""
    last_run_id = ""
    user_entries: list[dict[str, str]] = []
    for item in turns:
        row: dict[str, Any] = {"role": item["role"], "content": item["text"]}
        if item.get("engine"):
            row["engine"] = item["engine"]
        msgs.append(row)
        if item.get("runId"):
            last_run_id = item["runId"]
        if item["role"] == "user":
            last_user_text = item["text"]
            user_entries.append({
                "kind": "goal" if not user_entries else "amend",
                "text": item["text"],
            })
        elif item["role"] == "assistant":
            last_assistant_text = item["text"]

    # 查找最后一个 end 事件状态
    last_status = "success"
    last_why = ""
    for _, _, ev in reversed(_scan_event_lines(run_dir / "events.jsonl")):
        if isinstance(ev, dict) and ev.get("act") == "end" and not ev.get("agent_id") and not ev.get("childId"):
            last_status = str(ev.get("status") or "success")
            last_why = str(ev.get("why") or "")
            if not last_run_id and ev.get("run_id"):
                last_run_id = str(ev["run_id"])
            break

    base.update({
        "run_id": last_run_id,
        "status": last_status,
        "why": last_why,
        "final": last_assistant_text,
        "task": last_user_text[:2000],
        "msgs": msgs,
        "public_reply_persisted": bool(last_assistant_text),
    })
    if user_entries:
        from . import task_input as _TI

        eff = {
            "taskId": last_run_id or uuid.uuid4().hex,
            "revision": len(user_entries),
            "entries": user_entries,
        }
        eff["contentHash"] = _TI.requirements_hash(eff)
        base["taskInput"] = {
            "id": eff["taskId"],
            "revision": eff["revision"],
            "kind": "new" if len(user_entries) == 1 else "amend",
            "messageStart": 0,
        }
        base["effectiveRequirements"] = eff
    return base


# ---------------------------------------------------------------------------
# 磁盘文件回滚（Git 与非 Git 工作区）+ 回滚前 after-blobs 备份
# ---------------------------------------------------------------------------


def _display_rel(ws_root: Path, rel: str, multi_ws: bool) -> str:
    if not multi_ws:
        return rel
    name = ws_root.name or str(ws_root)
    return f"{name}/{rel}"


def _is_ancestor_rel(anc: str, desc: str) -> bool:
    """判断规范相对路径 `anc` 是否是 `desc` 的严格祖先路径（兼容大小写不敏感文件系统）。"""
    a = _rel_key(anc).rstrip("/")
    d = _rel_key(desc).rstrip("/")
    if not a or not d or a == d:
        return False
    return d.startswith(a + "/")


def _paths_conflict_hierarchy(rel_a: str, rel_b: str) -> bool:
    ka = _rel_key(rel_a).rstrip("/")
    kb = _rel_key(rel_b).rstrip("/")
    if not ka or not kb:
        return False
    return ka == kb or kb.startswith(ka + "/") or ka.startswith(kb + "/")


def _backup_disk_before_mutate(run_dir: Path, target: Path, rel: str, action: str) -> dict[str, Any]:
    """在修改或删除工作区文件前，按块流式将当前字节与权限位持久化至 `rewind-blobs` 并核对可读性。"""
    if _is_link_or_junction(target):
        raise OSError(f"目标路径包含符号链接或目录联接，拒绝备份与修改：{rel}")
    io_t = io_path(target)
    try:
        is_file = io_t.is_file()
    except NotADirectoryError:
        is_file = False
    if is_file:
        st = io_t.stat()
        file_mode = int(st.st_mode) & 0o777
        blob_id, actual_size, _ = _store_blob_from_file(run_dir, target)
        ok_blob, reason = _verify_blob_readable(run_dir, blob_id, expected_size=actual_size)
        if not ok_blob:
            raise OSError(f"备份校验失败（{reason}）")
        planned_state = {
            "exists": True,
            "kind": "file",
            "sha256": blob_id,
            "size": actual_size,
            "mode": file_mode,
        }
        return {
            "rel": rel,
            "action": action,
            "existedBeforeRollback": True,
            "afterBlob": blob_id,
            "afterSha256": blob_id,
            "afterSize": actual_size,
            "afterMode": file_mode,
            "afterKind": "file",
            "plannedDiskState": planned_state,
        }
    planned_state = _capture_path_state(target)
    return {
        "rel": rel,
        "action": action,
        "existedBeforeRollback": False,
        "afterBlob": None,
        "afterSha256": None,
        "afterSize": 0,
        "afterMode": None,
        "afterKind": planned_state["kind"],
        "plannedDiskState": planned_state,
    }


def _backup_approved_version(run_dir: Path, target: Path, rel: str, action: str,
                             approved: dict[str, Any]) -> dict[str, Any]:
    backup = _backup_disk_before_mutate(run_dir, target, rel, action)
    if not _path_state_matches(backup["plannedDiskState"], approved)[0]:
        raise OSError("归属核验后文件已被修改，保留当前版本")
    return backup


def _validate_backup_entry(run_dir: Path, backup: Any) -> tuple[bool, str]:
    """校验单条备份记录：回滚前已存在的文件必须具备持久化且可读的完整备份；原先不存在的路径无需内容备份。"""
    if not isinstance(backup, dict):
        return False, "missing_backup_record"
    if not backup.get("existedBeforeRollback"):
        return True, ""
    if backup.get("afterSkipped"):
        return False, "backup_skipped"
    blob_id = str(backup.get("afterBlob") or "")
    if not blob_id:
        return False, "missing_after_blob"
    expected_size = backup.get("afterSize")
    return _verify_blob_readable(
        run_dir,
        blob_id,
        expected_size=int(expected_size) if expected_size is not None else None,
    )


def _validate_and_prune_plan_backups(
    run_dir: Path,
    root: Path,
    writes: list[dict[str, Any]],
    deletions: list[dict[str, Any]],
    skipped: list[str],
    warnings: list[str],
    conflicts: list[dict[str, Any]],
    *,
    blocked_rels: set[str],
    multi_ws: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Git 与非 Git 规划共用的备份可用性校验与依赖裁剪：无完整备份则保留原文件及依赖其腾位置的操作。"""
    partial = False
    blocked_keys: set[str] = {_rel_key(r) for r in blocked_rels if r}
    blocked_raw: list[str] = [r for r in blocked_rels if r]
    skipped_set = set(skipped)

    def _note_skip(rel: str, disp: str, reason: str, message: str) -> None:
        nonlocal partial
        partial = True
        if disp not in skipped_set:
            skipped.append(disp)
            skipped_set.add(disp)
        if message not in warnings:
            warnings.append(message)
        conflicts.append({"path": disp, "rel": rel, "reason": reason, "detail": message})
        rk = _rel_key(rel)
        if rk not in blocked_keys:
            blocked_keys.add(rk)
            blocked_raw.append(rel)

    valid_deletions: list[dict[str, Any]] = []
    for item in deletions:
        rel = item["rel"]
        disp = item["disp"]
        ok_bk, bk_reason = _validate_backup_entry(run_dir, item.get("backup"))
        if not ok_bk:
            _note_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留原文件：{disp}")
            continue
        valid_deletions.append(item)

    valid_writes: list[dict[str, Any]] = []
    for item in writes:
        rel = item["rel"]
        disp = item["disp"]
        ok_bk, bk_reason = _validate_backup_entry(run_dir, item.get("backup"))
        if not ok_bk:
            _note_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留原文件：{disp}")
            continue
        valid_writes.append(item)

    # 固定点裁剪：任何依赖未备份/已保留路径腾出位置（祖先或子孙路径冲突）的操作一并跳过
    changed = True
    while changed:
        changed = False
        next_writes: list[dict[str, Any]] = []
        for item in valid_writes:
            rel = item["rel"]
            disp = item["disp"]
            blocker = next((b for b in blocked_raw if _paths_conflict_hierarchy(rel, b)), None)
            if blocker is not None:
                _note_skip(
                    rel,
                    disp,
                    "blocked_by_preserved_path",
                    f"路径依赖未处理的保留文件（{_display_rel(root, blocker, multi_ws)}），已跳过还原：{disp}",
                )
                changed = True
                continue
            next_writes.append(item)
        valid_writes = next_writes

        next_deletions: list[dict[str, Any]] = []
        for item in valid_deletions:
            rel = item["rel"]
            disp = item["disp"]
            blocker = next((b for b in blocked_raw if _rel_key(b) == _rel_key(rel)), None)
            if blocker is not None:
                _note_skip(
                    rel,
                    disp,
                    "blocked_by_preserved_path",
                    f"路径已被标记保留，跳过删除：{disp}",
                )
                changed = True
                continue
            next_deletions.append(item)
        valid_deletions = next_deletions

    return valid_writes, valid_deletions, partial


def _attach_planned_post_rewind_states(
    writes: list[dict[str, Any]],
    deletions: list[dict[str, Any]],
) -> None:
    """为每条计划操作附加预期回滚后磁盘状态（供中断恢复与撤销前冲突预检使用）。"""
    write_rels = [item["rel"] for item in writes]
    for item in deletions:
        rel = item["rel"]
        bk = item.get("backup")
        if not isinstance(bk, dict):
            continue
        becomes_dir = any(_is_ancestor_rel(rel, w_rel) for w_rel in write_rels)
        if becomes_dir:
            bk["expectedPostRewindState"] = {
                "exists": True,
                "kind": "dir",
                "sha256": None,
                "size": 0,
                "mode": None,
            }
        else:
            bk["expectedPostRewindState"] = {
                "exists": False,
                "kind": "absent",
                "sha256": None,
                "size": 0,
                "mode": None,
            }
    for item in writes:
        bk = item.get("backup")
        if not isinstance(bk, dict):
            continue
        bk["expectedPostRewindState"] = {
            "exists": True,
            "kind": "file",
            "sha256": item.get("desiredSha256"),
            "size": item.get("desiredSize"),
            "mode": item.get("mode"),
            "gitExecOnly": bool(item.get("gitExecOnly")),
        }


# ---------------------------------------------------------------------------
# 本轮写入归属证据收集与跨会话共享目录核对（P0-02）
# ---------------------------------------------------------------------------

_ATTRIBUTION_WRITE_TOOLS = frozenset({
    "write_project_file",
    "edit_project_file",
    "create_project_file",
    "download_project_file",
    "restore_project_file",
    "undo_own_project_write",
    "export_artifact_to_project",
    "write_to_file",
    "write_file",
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
})

_ATTRIBUTION_DELETE_TOOLS = frozenset({
    "delete_project_file",
    "delete_file",
    "remove_file",
    "unlink_file",
    "rm_file",
})

_ATTRIBUTION_RENAME_TOOLS = frozenset({
    "rename_project_file",
    "move_project_file",
    "rename_file",
    "move_file",
})

_ATTRIBUTION_SHELL_TOOLS = frozenset({
    "run_command",
    "run_in_terminal",
    "bash",
    "shell",
    "exec",
    "exec_command",
    "execute_command",
    "terminal",
    "powershell",
    "cmd",
    "run_project_shell",
    "run_project_check",
})

_TOOL_SINGLE_PATH_KEYS = (
    "TargetFile",
    "target_file",
    "Path",
    "path",
    "file_path",
    "filePath",
    "AbsolutePath",
    "absolute_path",
    "relative_path",
    "relativePath",
    "file",
    "filename",
    "notebook_path",
)

_TOOL_OLD_PATH_KEYS = (
    "old_path",
    "oldPath",
    "source_path",
    "sourcePath",
    "from_path",
    "fromPath",
    "from",
    "src",
    "source",
)

_TOOL_NEW_PATH_KEYS = (
    "new_path",
    "newPath",
    "dest_path",
    "destPath",
    "target_path",
    "targetPath",
    "to_path",
    "toPath",
    "to",
    "dst",
    "dest",
    "destination",
)

_TOOL_LIST_KEYS = ("files", "paths", "relative_paths", "TargetFiles", "changes")

_TOOL_PATCH_PATH_RE = re.compile(
    r"^(?:\*\*\*\s+(?:Add|Update|Delete|Move to)\s+File:\s+|\*\*\*\s+Move to:\s+|(?:\+\+\+|---)\s+(?:[ab]/)?)(.+?)\s*$",
    re.MULTILINE,
)


def _normalize_tool_id(name: str) -> str:
    raw = str(name or "").strip().lower()
    if ":" in raw:
        raw = raw.rsplit(":", 1)[-1]
    if "." in raw:
        raw = raw.rsplit(".", 1)[-1]
    return raw


def _resolve_rel_under_root(root: Path, raw_path: Any) -> str:
    """将工具参数中的路径严格解析为相对 `root` 的 POSIX 路径；越界或指向其他目录返回空串。"""
    s = str(raw_path or "").strip().strip('"').strip("'")
    if not s or "\x00" in s or s == "/dev/null":
        return ""
    try:
        root_res = resolve_path(root)
    except OSError:
        root_res = root
    p = Path(s)
    if p.is_absolute():
        try:
            relative = resolve_path(p).relative_to(root_res)
            # Windows resolves both absolute arguments of a case-only rename
            # to the current spelling. Keep the tool's original basename.
            if p.name and p.name.casefold() == relative.name.casefold():
                relative = relative.with_name(p.name)
            rel = relative.as_posix()
        except (OSError, ValueError):
            try:
                rel = p.relative_to(root).as_posix()
            except ValueError:
                return ""
        s = rel
    norm = _normalize_rel(s)
    if not norm or norm == "." or norm.startswith("../") or "/../" in norm:
        return ""
    if any(part in ("..", "") for part in Path(norm).parts):
        return ""
    return norm


def _extract_tool_event_paths(
    root: Path, row: dict[str, Any], *, allow_relative: bool = True,
) -> tuple[list[str], list[tuple[str, str]], bool]:
    """从单条 `act == 'tool'` 事件提取明确写入/删除/重命名的相对路径；返回 `(paths, rename_pairs, is_shell)`。"""
    tname = _normalize_tool_id(str(row.get("tool") or ""))
    kind = str(row.get("kind") or "").strip().lower()
    if tname in _ATTRIBUTION_SHELL_TOOLS:
        return [], [], True

    is_rename = tname in _ATTRIBUTION_RENAME_TOOLS
    is_delete = tname in _ATTRIBUTION_DELETE_TOOLS
    is_write = (tname in _ATTRIBUTION_WRITE_TOOLS) or (kind == "edit")
    if not (is_write or is_delete or is_rename):
        return [], [], False

    args = row.get("args")
    if not isinstance(args, dict):
        return [], [], False

    raw_paths: list[str] = []
    rename_pairs: list[tuple[str, str]] = []

    def _collect_from_mapping(mapping: dict[str, Any]) -> None:
        old_val = ""
        new_val = ""
        for k in _TOOL_OLD_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                old_val = v.strip()
                raw_paths.append(old_val)
                break
        for k in _TOOL_NEW_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                new_val = v.strip()
                raw_paths.append(new_val)
                break
        if old_val and new_val:
            old_rel = _resolve_rel_under_root(root, old_val)
            new_rel = _resolve_rel_under_root(root, new_val)
            if old_rel and new_rel:
                rename_pairs.append((old_rel, new_rel))
        for k in _TOOL_SINGLE_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                raw_paths.append(v.strip())

    _collect_from_mapping(args)
    for lk in _TOOL_LIST_KEYS:
        seq = args.get(lk)
        if isinstance(seq, list):
            for item in seq:
                if isinstance(item, str) and item.strip():
                    raw_paths.append(item.strip())
                elif isinstance(item, dict):
                    _collect_from_mapping(item)

    for pk in ("patch", "diff", "input"):
        raw_p = args.get(pk)
        if isinstance(raw_p, str) and raw_p:
            last_update = ""
            for line in raw_p.splitlines():
                m_upd = re.match(r"^\*\*\*\s+Update File:\s+(.+?)\s*$", line)
                if m_upd:
                    last_update = m_upd.group(1).strip()
                m_mov = re.match(r"^\*\*\*\s+Move to:\s+(.+?)\s*$", line)
                if m_mov and last_update:
                    old_rel = _resolve_rel_under_root(root, last_update)
                    new_rel = _resolve_rel_under_root(root, m_mov.group(1).strip())
                    if old_rel and new_rel:
                        rename_pairs.append((old_rel, new_rel))
            for m in _TOOL_PATCH_PATH_RE.finditer(raw_p):
                cand = m.group(1).strip()
                if cand and cand != "/dev/null":
                    raw_paths.append(cand)

    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        if not allow_relative and not Path(raw).is_absolute():
            continue
        rel = _resolve_rel_under_root(root, raw)
        if rel and rel not in seen:
            seen.add(rel)
            resolved.append(rel)
    return resolved, rename_pairs, False


def _collect_turn_tool_evidence(
    events_path: Path | None,
    cut_offset: int,
    run_id: str,
    root: Path,
    *, resource_ids: set[str], multi_root: bool, case_insensitive: bool,
) -> dict[str, Any]:
    """扫描本轮事件流，提取外部 CLI 标志、显式写/删/重命名工具路径以及是否存在未结构化的 shell 工具。"""
    result: dict[str, Any] = {
        "isCliTurn": False,
        "attributedPaths": set(),
        "explicitAfterHashes": {},
        "explicitDeletes": set(),
        "renamePairs": [],
    }
    if events_path is None or not io_path(events_path).is_file():
        return result

    rid = str(run_id or "").strip()
    lines = _scan_event_lines(events_path)
    turn_rows: list[dict[str, Any]] = []
    for pos, _, row in lines:
        if pos < cut_offset or not isinstance(row, dict):
            continue
        if row.get("agent_id") or row.get("childId"):
            continue
        row_rid = str(row.get("run_id") or "").strip()
        if rid and row_rid != rid:
            continue
        turn_rows.append(row)

    failed_action_ids: set[str] = set()
    for row in turn_rows:
        act = str(row.get("act") or "")
        if act == "run_config" and str(row.get("crew") or "").strip().lower() == "cli":
            result["isCliTurn"] = True
        elif act == "tool":
            aid = str(row.get("action_id") or "").strip()
            if aid and (row.get("ok") is False or str(row.get("state") or "") == "failed"):
                failed_action_ids.add(aid)

    for row in turn_rows:
        if row.get("act") != "tool":
            continue
        state = str(row.get("state") or "")
        ok_val = row.get("ok")
        aid = str(row.get("action_id") or "").strip()
        # 明确失败的工具（如写前版本冲突被拒绝）绝不视为本轮成功写入
        if ok_val is False or state == "failed":
            continue
        if state == "running" or (aid and aid in failed_action_ids):
            continue
        args = row.get("args") if isinstance(row.get("args"), dict) else {}
        resource_id = (row.get("resourceId") or row.get("resource_id")
                       or args.get("resourceId") or args.get("resource_id"))
        if resource_id and str(resource_id) not in resource_ids:
            continue
        paths, renames, _ = _extract_tool_event_paths(
            root, row, allow_relative=bool(resource_id) or not multi_root,
        )
        for rel in paths:
            rk = rel.casefold() if case_insensitive else rel
            result["attributedPaths"].add(rk)
            result["explicitAfterHashes"].pop(rk, None)
            result["explicitDeletes"].discard(rk)
            if (_normalize_tool_id(row.get("tool")) in _ATTRIBUTION_DELETE_TOOLS
                    or any(src == rel for src, _ in renames)):
                result["explicitDeletes"].add(rk)
                continue
            after_h = row.get("afterSha256") or row.get("afterHash")
            if isinstance(after_h, str) and re.fullmatch(r"[0-9a-f]{64}", after_h):
                result["explicitAfterHashes"][rk] = after_h
        if renames:
            result["renamePairs"].extend(renames)

    return result


def _thread_is_cli_bound(thread: dict[str, Any] | None) -> bool:
    if not isinstance(thread, dict):
        return False
    eb = thread.get("engineBinding")
    if isinstance(eb, dict) and str(eb.get("kind") or "").lower() == "cli":
        return True
    ceb = thread.get("cliEngineBinding")
    if isinstance(ceb, dict) and (str(ceb.get("kind") or "").lower() == "cli" or ceb.get("engine")):
        return True
    return False


def _build_workspace_attribution_context(
    run_dir: Path,
    root: Path,
    checkpoint: dict[str, Any],
    *,
    cid: str = "",
    thread: dict[str, Any] | None = None,
    events_path: Path | None = None,
    cut_offset: int = 0,
    run_id: str = "",
) -> dict[str, Any]:
    """按实际检出目录构建本轮归属核对上下文（结合 change_history、工具事件、CLI 类型与跨会话共享检测）。"""
    effective_cid = str(cid or checkpoint.get("conversationId") or "").strip()
    effective_rid = str(run_id or checkpoint.get("runId") or "").strip()
    cp_created = checkpoint.get("createdAt")
    since_ts = float(cp_created) if isinstance(cp_created, (int, float)) else None

    from . import change_history as _CH_ATTR

    # A relative filename in a tool call belongs to one resource. In a project
    # with several checkouts it is ambiguous without a resource or absolute path.
    thread_data = thread or {}
    resources = [thread_data.get("workResource")]
    snapshot = thread_data.get("resourceSnapshot")
    if isinstance(snapshot, dict):
        resources.extend(snapshot.get("resources") or [])
    if effective_cid and thread_data.get("projectId"):
        from . import projects
        try:
            resources.extend(projects.scope(effective_cid).get("resources") or [])
        except (OSError, W.Problem):
            pass
    root_key = _CH_ATTR._canonical_resource_key(root)
    resource_ids = {
        str(res["id"]) for res in resources
        if isinstance(res, dict) and res.get("id")
        and _CH_ATTR._canonical_resource_key(res.get("path")) == root_key
    }
    case_insensitive = _CH_ATTR._path_is_case_insensitive(root)
    tool_info = _collect_turn_tool_evidence(
        events_path, cut_offset, effective_rid, root, resource_ids=resource_ids,
        multi_root=len(checkpoint.get("workspaces") or []) > 1,
        case_insensitive=case_insensitive,
    )
    ch_info: dict[str, Any] = {
        "hasOwnRecords": False,
        "hasUnknownOwnRecord": False,
        "verifiedPaths": {},
        "observedPaths": {},
        "importedPaths": set(),
        "otherThreadsOnRoot": set(),
        "otherThreadTouches": {},
        "ownMaxSeq": 0,
    }
    if effective_cid:
        try:
            ch_info = _CH_ATTR.turn_attribution_summary(
                effective_cid,
                effective_rid,
                str(root),
                since_ts=since_ts,
            )
        except Exception:
            pass

    return {
        "caseInsensitive": case_insensitive,
        "isCliTurn": bool(tool_info.get("isCliTurn") or _thread_is_cli_bound(thread)),
        "toolInfo": tool_info,
        "chInfo": ch_info,
    }


def _evaluate_path_attribution(
    rel: str,
    disp: str,
    cur_state: dict[str, Any],
    attr_ctx: dict[str, Any] | None,
) -> tuple[str, str]:
    """核对单条路径是否归属本轮且未被本轮结束后的外部或他会话写入覆盖；返回 `(decision, message)`。"""
    if not attr_ctx:
        return "unattributed", f"无法核实本轮文件版本，已保留：{disp}"
    rk = rel.casefold() if attr_ctx["caseInsensitive"] else rel
    ch_info = attr_ctx.get("chInfo") or {}
    tool_info = attr_ctx.get("toolInfo") or {}
    verified = (ch_info.get("verifiedPaths") or {}).get(rk)
    observed = (ch_info.get("observedPaths") or {}).get(rk)
    in_tools = rk in (tool_info.get("attributedPaths") or set())
    other_touches = (ch_info.get("otherThreadTouches") or {}).get(rk) or []

    # 1. 归属证明：仅认可经过核实的 change_history 写入或显式文件改/删/重命名工具调用，
    #    绝不单凭全目录前后差异（observed_during_action）、mtime、imported 标志或截断摘要证明归属。
    if verified is None and not in_tools:
        if other_touches:
            return "other_session_file", f"文件由其他会话创建或修改，已保留当前文件：{disp}"
        if attr_ctx.get("isCliTurn"):
            return "unattributed_cli", f"外部 CLI 写入证据不完整，无法确认归属本轮，已保留当前文件：{disp}"
        return "unattributed", f"文件未归属本轮修改，已保留当前文件：{disp}"

    # 2. 跨会话后发修改检查
    own_seq = int((verified or observed or {}).get("seq") or 0)
    for touch in other_touches:
        t_seq = int(touch.get("seq") or 0)
        if (not verified or t_seq > own_seq
                or int(verified.get("firstSeq", own_seq)) < t_seq < own_seq):
            return "other_session_conflict", f"文件在本轮期间或之后已被其他会话修改，已保留当前文件：{disp}"

    # 3. 轮末版本核对：防止覆盖本轮结束后其他会话或外部编辑器的保存
    expected_after = None
    if isinstance(verified, dict) and isinstance(verified.get("after"), dict):
        expected_after = verified["after"]
    elif in_tools and isinstance(observed, dict) and isinstance(observed.get("after"), dict):
        expected_after = observed["after"]

    expected_after = expected_after or {}
    exp_kind = expected_after.get("kind")
    explicit_hash = (tool_info.get("explicitAfterHashes") or {}).get(rk)
    if exp_kind == "absent" or (not exp_kind and rk in tool_info.get("explicitDeletes", set())):
        if cur_state.get("kind") not in {"absent", "dir"}:
            return "post_turn_modified", f"文件在本轮结束后被重新创建，已保留当前文件：{disp}"
    else:
        hashes = {h for h in (expected_after.get("hash"), explicit_hash) if h}
        if not hashes:
            return "unverified_version", f"无法核实本轮写入后的文件版本，已保留当前内容：{disp}"
        if cur_state.get("kind") != "file" or hashes != {cur_state.get("sha256")}:
            return "post_turn_modified", f"文件已被其他会话或外部编辑器修改，已保留当前内容：{disp}"

    return "allowed", ""


def _verified_before_differs(rel: str, cur_state: dict[str, Any], attr_ctx: dict[str, Any] | None) -> bool:
    # A later verified write can return a file to the checkpoint bytes. The
    # actual pre-write version may still belong to a different writer.
    if not attr_ctx:
        return False
    key = rel.casefold() if attr_ctx["caseInsensitive"] else rel
    entry = attr_ctx["chInfo"]["verifiedPaths"].get(key)
    if not entry or (entry.get("after") or {}).get("hash") != cur_state.get("sha256"):
        return False
    before = entry.get("before") or {}
    return before.get("kind") == "absent" or before.get("hash") != cur_state.get("sha256")


def _use_verified_before_images(
    writes: list[dict[str, Any]], deletions: list[dict[str, Any]],
    attr_ctx: dict[str, Any] | None, skipped: list[str], warnings: list[str],
    conflicts: list[dict[str, Any]], blocked_rels: set[str],
) -> bool:
    """A checkout checkpoint may predate edits made before our first write."""
    from . import change_history

    if not attr_ctx:
        return False
    verified = attr_ctx["chInfo"]["verifiedPaths"]
    partial = False
    for item in writes + deletions:
        rel = item["rel"]
        entry = verified.get(rel.casefold() if attr_ctx["caseInsensitive"] else rel)
        if not entry:
            continue
        before = entry.get("before") or {}
        backup = item["backup"]
        removing = backup["action"] == "removed"
        if before.get("kind") == "absent" and not backup.get("caseFrom"):
            if not removing:
                writes.remove(item)
                if backup.get("existedBeforeRollback"):
                    backup["action"] = "removed"
                    deletions.append(item)
            continue
        if before.get("hash") and before["hash"] == item.get("desiredSha256"):
            continue
        try:
            content = change_history.raw_content(before)
        except (W.Problem, OSError, KeyError):
            content = None
        if content is None or backup.get("caseFrom"):
            msg = f"无法核实本轮首次写入前的内容，已保留当前文件：{item['disp']}"
            (deletions if removing else writes).remove(item)
            blocked_rels.add(rel)
            skipped.append(item["disp"])
            warnings.append(msg)
            conflicts.append({"path": item["disp"], "rel": rel, "reason": "unknown_before", "detail": msg})
            partial = True
            continue
        if removing:
            deletions.remove(item)
            writes.append(item)
            backup["action"] = "restored"
        item.update(desiredBytes=content, desiredSha256=before["hash"], desiredSize=len(content),
                    mode=backup.get("afterMode") or item.get("mode"))
    return partial


def _ensure_blocking_parent_deletions(
    run_dir: Path,
    root: Path,
    writes: list[dict[str, Any]],
    deletions: list[dict[str, Any]],
    skipped: list[str],
    warnings: list[str],
    conflicts: list[dict[str, Any]],
    *,
    blocked_rels: set[str],
    attr_ctx: dict[str, Any] | None,
    multi_ws: bool,
) -> bool:
    """若待还原文件的某个父路径段当前被普通文件占位，将其纳入阶段一删除并先预备份。"""
    del_keys = {_rel_key(item["rel"]) for item in deletions}
    write_keys = {_rel_key(item["rel"]) for item in writes}
    blocked_keys = {_rel_key(r) for r in blocked_rels}
    partial = False
    for item in writes:
        parts = Path(item["rel"]).parts
        for depth in range(1, len(parts)):
            anc_rel = "/".join(parts[:depth])
            anc_key = _rel_key(anc_rel)
            if anc_key in del_keys or anc_key in write_keys or anc_key in blocked_keys:
                continue
            anc_target = _safe_target_path(root, anc_rel)
            if anc_target is None:
                continue
            io_anc = io_path(anc_target)
            try:
                anc_is_file = io_anc.is_file()
            except NotADirectoryError:
                anc_is_file = False
            if anc_is_file:
                disp = _display_rel(root, anc_rel, multi_ws)
                cur_state = _capture_path_state(anc_target)
                decision, msg = _evaluate_path_attribution(anc_rel, disp, cur_state, attr_ctx)
                if decision != "allowed":
                    if disp not in skipped:
                        skipped.append(disp)
                    if msg not in warnings:
                        warnings.append(msg)
                    conflicts.append({"path": disp, "rel": anc_rel, "reason": decision, "detail": msg})
                    blocked_rels.add(anc_rel)
                    blocked_keys.add(anc_key)
                    partial = True
                    continue
                try:
                    bk = _backup_approved_version(run_dir, anc_target, anc_rel, "removed", cur_state)
                except OSError as exc:
                    if disp not in skipped:
                        skipped.append(disp)
                    err_msg = f"备份占位文件失败 {disp}：{exc}"
                    warnings.append(err_msg)
                    conflicts.append({"path": disp, "rel": anc_rel, "reason": "backup_failed", "detail": err_msg})
                    blocked_rels.add(anc_rel)
                    blocked_keys.add(anc_key)
                    partial = True
                    continue
                deletions.append({
                    "rel": anc_rel,
                    "disp": disp,
                    "backup": bk,
                    "plannedDiskState": bk["plannedDiskState"],
                })
                del_keys.add(anc_key)
    return partial


def _plan_git_workspace_rollback(
    run_dir: Path,
    ws_cp: dict[str, Any],
    *,
    multi_ws: bool,
    attr_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """只读分析 Git 工作区变更，核对分支、`git ls-tree` 条目类型与归属，并按块预备份全部待改/待删文件。"""
    root = Path(ws_cp["root"])
    deletions: list[dict[str, Any]] = []
    writes: list[dict[str, Any]] = []
    skipped: list[str] = []
    warnings: list[str] = []
    conflicts: list[dict[str, Any]] = []
    blocked_rels: set[str] = set()
    partial = False

    if not io_path(root).is_dir() or not _is_git_repo_root(root):
        warnings.append(f"工作区 {root.name} 已不存在或不再是 Git 仓库，跳过文件回滚。")
        return {
            "root": str(root),
            "mode": "git",
            "deletions": deletions,
            "writes": writes,
            "skipped": skipped,
            "warnings": warnings,
            "conflicts": conflicts,
            "partial": True,
            "plannedBackup": {"root": str(root), "entries": []},
        }

    before_head = str(ws_cp.get("beforeHead") or "")
    before_branch = str(ws_cp.get("beforeBranch") or "")
    before_dirty: dict[str, dict[str, Any]] = dict(ws_cp.get("beforeDirty") or {})

    after_branch = _git_current_branch(root)
    if before_branch and after_branch != before_branch:
        warnings.append(
            f"仓库 {root.name} 已从分支 {before_branch} 切换至 {after_branch}，"
            "为避免破坏目标分支工作区已跳过该仓库自动回滚。"
        )
        return {
            "root": str(root),
            "mode": "git",
            "deletions": deletions,
            "writes": writes,
            "skipped": skipped,
            "warnings": warnings,
            "conflicts": conflicts,
            "partial": True,
            "plannedBackup": {"root": str(root), "entries": []},
        }

    rc_h, after_head_b, _ = _git_run(root, "rev-parse", "--verify", "HEAD")
    after_head = after_head_b.decode("utf-8", errors="replace").strip() if rc_h == 0 else ""

    candidates: set[str] = set(before_dirty.keys())

    if after_head != before_head:
        # 校验未处于分离头且 before_head 是 after_head 的合法祖先
        rc_sym, _, _ = _git_run(root, "symbolic-ref", "--quiet", "HEAD")
        detached = rc_sym != 0
        is_ancestor = False
        if before_head and after_head and not detached:
            rc_anc, _, _ = _git_run(root, "merge-base", "--is-ancestor", before_head, after_head)
            is_ancestor = rc_anc == 0
        if detached or not is_ancestor:
            warnings.append(
                f"仓库 {root.name} 的 HEAD 已发生分支切换/重置或处于分离头状态，为避免破坏无关提交已跳过该仓库自动回滚。"
            )
            return {
                "root": str(root),
                "mode": "git",
                "deletions": deletions,
                "writes": writes,
                "skipped": skipped,
                "warnings": warnings,
                "conflicts": conflicts,
                "partial": True,
                "plannedBackup": {"root": str(root), "entries": []},
            }
        # 本轮内产生了前向本地提交：不破坏 HEAD/.git/index，仅还原受影响工作区文件并明确提示 partial
        partial = True
        warnings.append(
            f"仓库 {root.name} 在本轮期间产生了新的本地提交（{before_head[:8]} → {after_head[:8]}），"
            "已将工作区文件还原至本轮前状态并保留提交历史（未修改 HEAD/.git/index），如需撤销提交请手动检查 git log。"
        )
        rc_d, diff_b, _ = _git_run(root, "diff", "--name-only", "-z", before_head, after_head)
        if rc_d == 0:
            for token in diff_b.split(b"\0"):
                rel = token.decode("utf-8", errors="replace").replace("\\", "/")
                if rel and not _should_ignore_rel(root, rel, is_git=True):
                    candidates.add(rel)

    rc_s, st_b, _ = _git_run(root, "status", "--porcelain=v1", "-uall", "-z")
    if rc_s == 0:
        for rel in _parse_git_status_z(st_b).keys():
            if not _should_ignore_rel(root, rel, is_git=True):
                candidates.add(rel)

    head_entries: dict[str, tuple[str, str] | None] = {}

    def head_entry(rel: str) -> tuple[str, str] | None:
        if rel not in head_entries:
            head_entries[rel] = _git_ls_tree_entry(root, before_head, rel) if before_head else None
        return head_entries[rel]

    # Git can report a clean tree for both a spelling-only rename and a
    # verified write back to HEAD after another writer's intervening save.
    verified = ((attr_ctx or {}).get("chInfo") or {}).get("verifiedPaths") or {}
    for entry in verified.values():
        rel = entry.get("path")
        if rel and rel not in candidates and (entry.get("after") or {}).get("hash") and head_entry(rel):
            candidates.add(rel)
    rename_pairs = ((attr_ctx or {}).get("toolInfo") or {}).get("renamePairs", ())
    for old, new in rename_pairs:
        if old != new and old.casefold() == new.casefold() and (old in candidates or new in candidates or head_entry(old)):
            candidates.update((old, new))

    # A staged rename reports both names. They can resolve to the same file
    # even when Git considers one of them new. Never delete that alias first.
    groups: dict[str, list[str]] = {}
    for rel in candidates:
        groups.setdefault(rel.casefold(), []).append(rel)
    collisions = {rel for group in groups.values() if len(group) > 1 for rel in group}
    before_names = {
        rel: True for rel in collisions
        if (before_dirty[rel].get("exists") if rel in before_dirty else head_entry(rel))
    }
    # A new file created and case-only renamed in the same turn can appear under
    # both spellings in candidates. Collapse confirmed same-file aliases to the
    # actual on-disk spelling so Phase 1 unlinks it once instead of failing the
    # second alias with changed_mid_exec:path_deleted.
    dropped_new_aliases = _drop_duplicate_new_case_aliases(
        root,
        [[rel for rel in group if rel not in before_names] for group in groups.values() if len(group) > 1],
    )
    if dropped_new_aliases:
        candidates -= dropped_new_aliases
        collisions -= dropped_new_aliases
    aliases = _case_aliases(root, before_names, dict.fromkeys(collisions - before_names.keys()))
    for rel in sorted(candidates - set(aliases.values())):
        if _should_ignore_rel(root, rel, is_git=True):
            continue
        disp = _display_rel(root, rel, multi_ws)
        target = _safe_target_path(root, rel)
        if target is None:
            skipped.append(disp)
            warnings.append(f"路径不安全或包含符号链接，已跳过：{disp}")
            blocked_rels.add(rel)
            partial = True
            continue
        cur_state = _capture_path_state(target)
        cur_exists = cur_state["kind"] == "file"
        small_raw: bytes | None = None
        if cur_exists and _normalize_rel(rel).lower() in _EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
            try:
                small_raw = io_path(target).read_bytes()
            except OSError:
                small_raw = None
        if _is_ephemeral_mcp_file(root, rel, raw=small_raw):
            continue

        case_from = aliases.get(rel)
        if case_from and (not cur_exists or (rel, case_from) not in rename_pairs
                          or case_from.rpartition("/")[0] != rel.rpartition("/")[0]):
            msg = f"无法单独恢复文件名大小写，已保留当前文件：{case_from}"
            skipped.append(disp)
            warnings.append(msg)
            conflicts.append({"path": disp, "rel": rel, "reason": "case_rename_conflict", "detail": msg})
            blocked_rels.add(rel)
            partial = True
            continue
        if rel in before_dirty:
            b_info = before_dirty[rel]
            if b_info.get("skipped"):
                # 若文件未变化则静默跳过，否则报告超出检查点快照限制
                if cur_exists and int(cur_state.get("size") or -1) == int(b_info.get("size") or -2) and b_info.get("sha256") and cur_state.get("sha256") == b_info.get("sha256"):
                    continue
                skipped.append(disp)
                warnings.append(f"文件超过快照限制，未自动回滚：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            if not b_info.get("exists"):
                if cur_exists:
                    decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _backup_approved_version(run_dir, target, rel, "removed", cur_state)
                    except OSError as exc:
                        skipped.append(disp)
                        err_msg = f"备份待删文件失败 {disp}：{exc}"
                        warnings.append(err_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    deletions.append({
                        "rel": rel,
                        "disp": disp,
                        "backup": bk,
                        "plannedDiskState": bk["plannedDiskState"],
                    })
                continue
            b_mode = b_info.get("mode")
            if (
                cur_exists
                and cur_state.get("sha256") == b_info.get("sha256")
                and _posix_mode_matches(target, b_mode)
                and not case_from
                and not _verified_before_differs(rel, cur_state, attr_ctx)
            ):
                continue
            decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b_info.get("blob") or "")
            ok_pre, _ = _verify_blob_readable(run_dir, blob_id, expected_size=b_info.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，已跳过：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _backup_approved_version(run_dir, target, rel, "restored", cur_state)
            except OSError as exc:
                skipped.append(disp)
                err_msg = f"备份当前文件失败 {disp}：{exc}"
                warnings.append(err_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            if case_from:
                bk["caseFrom"] = case_from
            writes.append({
                "rel": rel,
                "disp": disp,
                "blob": blob_id,
                "expectedSize": b_info.get("size"),
                "desiredSha256": b_info.get("sha256") or blob_id,
                "desiredSize": b_info.get("size"),
                "mode": b_mode,
                "gitExecOnly": False,
                "backup": bk,
                "plannedDiskState": bk["plannedDiskState"],
            })
        else:
            ls_entry = head_entry(rel)
            if ls_entry is not None:
                git_mode, obj_type = ls_entry
                if obj_type == "blob" and git_mode in ("100644", "100755"):
                    target_mode = 0o755 if git_mode == "100755" else 0o644
                    head_bytes = _git_read_blob_worktree_bytes(root, before_head, rel)
                    if head_bytes is None:
                        skipped.append(disp)
                        warnings.append(f"读取 Git 历史文件失败，已跳过：{disp}")
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    head_sha = _sha256_bytes(head_bytes)
                    if (
                        cur_exists
                        and cur_state.get("sha256") == head_sha
                        and _posix_mode_matches(target, target_mode, git_exec_only=True)
                        and not case_from
                        and not _verified_before_differs(rel, cur_state, attr_ctx)
                    ):
                        continue
                    decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _backup_approved_version(run_dir, target, rel, "restored", cur_state)
                    except OSError as exc:
                        skipped.append(disp)
                        err_msg = f"备份当前文件失败 {disp}：{exc}"
                        warnings.append(err_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    if case_from:
                        bk["caseFrom"] = case_from
                    write_item: dict[str, Any] = {
                        "rel": rel,
                        "disp": disp,
                        "mode": target_mode,
                        "gitExecOnly": True,
                        "desiredSha256": head_sha,
                        "desiredSize": len(head_bytes),
                        "backup": bk,
                        "plannedDiskState": bk["plannedDiskState"],
                    }
                    if len(head_bytes) <= 2 * 1024 * 1024:
                        write_item["desiredBytes"] = head_bytes
                    else:
                        write_item["fromGitHead"] = before_head
                    writes.append(write_item)
                elif obj_type == "blob" and git_mode == "120000":
                    skipped.append(disp)
                    warnings.append(f"Git 符号链接（120000）不支持自动回滚，已跳过：{disp}")
                    blocked_rels.add(rel)
                    partial = True
                elif obj_type == "commit":
                    skipped.append(disp)
                    warnings.append(f"Git 子模块（commit）不支持自动回滚，已跳过：{disp}")
                    blocked_rels.add(rel)
                    partial = True
                elif obj_type == "tree":
                    if cur_exists:
                        decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                        if decision != "allowed":
                            skipped.append(disp)
                            warnings.append(attr_msg)
                            conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                            blocked_rels.add(rel)
                            partial = True
                            continue
                        try:
                            bk = _backup_approved_version(run_dir, target, rel, "removed", cur_state)
                        except OSError as exc:
                            skipped.append(disp)
                            err_msg = f"备份同名占位文件失败 {disp}：{exc}"
                            warnings.append(err_msg)
                            conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                            blocked_rels.add(rel)
                            partial = True
                            continue
                        deletions.append({
                            "rel": rel,
                            "disp": disp,
                            "backup": bk,
                            "plannedDiskState": bk["plannedDiskState"],
                        })
                else:
                    skipped.append(disp)
                    warnings.append(f"不支持自动回滚的 Git 条目类型（{git_mode} {obj_type}），已跳过：{disp}")
                    blocked_rels.add(rel)
                    partial = True
            else:
                if cur_exists:
                    decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _backup_approved_version(run_dir, target, rel, "removed", cur_state)
                    except OSError as exc:
                        skipped.append(disp)
                        err_msg = f"备份本轮新建文件失败 {disp}：{exc}"
                        warnings.append(err_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    deletions.append({
                        "rel": rel,
                        "disp": disp,
                        "backup": bk,
                        "plannedDiskState": bk["plannedDiskState"],
                    })

    if _use_verified_before_images(writes, deletions, attr_ctx, skipped, warnings, conflicts, blocked_rels):
        partial = True

    if _ensure_blocking_parent_deletions(
        run_dir,
        root,
        writes,
        deletions,
        skipped,
        warnings,
        conflicts,
        blocked_rels=blocked_rels,
        attr_ctx=attr_ctx,
        multi_ws=multi_ws,
    ):
        partial = True

    writes, deletions, val_partial = _validate_and_prune_plan_backups(
        run_dir,
        root,
        writes,
        deletions,
        skipped,
        warnings,
        conflicts,
        blocked_rels=blocked_rels,
        multi_ws=multi_ws,
    )
    if val_partial:
        partial = True

    _attach_planned_post_rewind_states(writes, deletions)
    planned_entries = [item["backup"] for item in deletions] + [item["backup"] for item in writes]
    return {
        "root": str(root),
        "mode": "git",
        "multiWs": multi_ws,
        "deletions": deletions,
        "writes": writes,
        "skipped": skipped,
        "warnings": warnings,
        "conflicts": conflicts,
        "blockedRels": sorted(blocked_rels),
        "partial": partial,
        "plannedBackup": {"root": str(root), "entries": planned_entries},
    }


def _has_exact_disk_spelling(root: Path, rel: str) -> bool:
    cur = root
    for part in Path(rel).parts:
        try:
            if part not in os.listdir(io_path(cur)):
                return False
        except OSError:
            return False
        cur = cur / part
    return True


def _same_volume_case_alias(root: Path, a: str, b: str) -> bool:
    """True only when two case-colliding paths resolve to one single directory entry."""
    if a == b or a.casefold() != b.casefold():
        return False
    try:
        if not os.path.samefile(io_path(root / a), io_path(root / b)):
            return False
    except OSError:
        return False
    parts_a = Path(a).parts
    parts_b = Path(b).parts
    if len(parts_a) != len(parts_b):
        return False
    for idx, (pa, pb) in enumerate(zip(parts_a, parts_b)):
        if pa != pb:
            try:
                names = set(os.listdir(io_path(root.joinpath(*parts_a[:idx]))))
            except OSError:
                return False
            if pa in names and pb in names:
                return False
    return True


def _drop_duplicate_new_case_aliases(root: Path, new_groups: list[list[str]]) -> set[str]:
    """Collapse case-only aliases of the same newly created file to its on-disk spelling."""
    dropped: set[str] = set()
    for group in new_groups:
        if len(group) < 2:
            continue
        safe = [rel for rel in sorted(group) if _safe_target_path(root, rel) is not None]
        visited: set[str] = set()
        for rel in safe:
            if rel in visited:
                continue
            cluster = [rel]
            visited.add(rel)
            for other in safe:
                if other not in visited and _same_volume_case_alias(root, rel, other):
                    cluster.append(other)
                    visited.add(other)
            if len(cluster) < 2:
                continue
            keeper = next((c for c in cluster if _has_exact_disk_spelling(root, c)), cluster[0])
            for c in cluster:
                if c != keeper:
                    dropped.add(c)
    return dropped


def _case_aliases(root: Path, before: dict, current: dict) -> dict[str, str]:
    """Pair spellings only when the volume actually resolves them to one entry."""
    missing = before.keys() - current.keys()
    if not missing:
        return {}
    added = {s.casefold(): s for s in current.keys() - before.keys()}
    matches = {}
    for old in missing:
        new = added.get(old.casefold())
        if new is None:
            continue
        try:
            if not os.path.samefile(io_path(root / old), io_path(root / new)):
                continue
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            # Keep an uncertain pair out of the deletion pass. Both identity
            # and spelling must still be confirmed immediately before mutation.
            pass
        # Two hard links on a case-sensitive volume also share an inode.
        # A failed listing must never split a confirmed alias into delete + write.
        if old.rpartition("/")[0] == new.rpartition("/")[0]:
            try:
                names = os.listdir(io_path((root / old).parent))
            except OSError:
                names = []
            if Path(old).name in names and Path(new).name in names:
                continue
        matches[old] = new
    return matches


def _case_destination(root: Path, source: str, dest: str) -> Path:
    src = _safe_target_path(root, source)
    dst = _safe_target_path(root, dest)
    if (src is None or dst is None or source.casefold() != dest.casefold()
            or source.rpartition("/")[0] != dest.rpartition("/")[0]
            or not os.path.samefile(io_path(src), io_path(dst))):
        raise OSError("文件名或路径已改变")
    names = os.listdir(io_path(src.parent))
    if Path(source).name not in names or Path(dest).name in names:
        raise OSError("文件名或路径已改变")
    # _safe_target_path resolves the current spelling on Windows. Keep the
    # requested basename for the actual rename, including on APFS.
    return src.parent / Path(dest).name


def _case_rename_only(entry: dict[str, Any]) -> bool:
    # If the bytes or mode changed, the existing atomic writer must publish
    # them under the requested spelling in one replace, with no prior unlink.
    expected = entry["expectedPostRewindState"]
    return _path_state_matches(entry["plannedDiskState"], expected,
                               git_exec_only=bool(expected.get("gitExecOnly")))[0]


def _plan_fs_workspace_rollback(
    run_dir: Path,
    ws_cp: dict[str, Any],
    *,
    multi_ws: bool,
    attr_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """只读分析非 Git 工作区变更与归属，并按块预备份全部待改/待删文件。"""
    root = Path(ws_cp["root"])
    deletions: list[dict[str, Any]] = []
    writes: list[dict[str, Any]] = []
    skipped: list[str] = []
    warnings: list[str] = []
    conflicts: list[dict[str, Any]] = []
    blocked_rels: set[str] = set()
    partial = False

    if not io_path(root).is_dir():
        warnings.append(f"工作目录 {root.name} 已不存在，跳过文件回滚。")
        return {
            "root": str(root),
            "mode": "fs",
            "deletions": deletions,
            "writes": writes,
            "skipped": skipped,
            "warnings": warnings,
            "conflicts": conflicts,
            "partial": True,
            "plannedBackup": {"root": str(root), "entries": []},
        }

    before_files: dict[str, dict[str, Any]] = dict(ws_cp.get("files") or {})
    cp_truncated = bool(ws_cp.get("truncated"))
    current_files, cur_truncated = _walk_fs_files(root, run_dir)
    if cp_truncated or cur_truncated:
        partial = True
        warnings.append(f"工作目录 {root.name} 文件数超过扫描上限，仅还原已记录的既有文件，不删除未纳入基线的新增文件。")

    aliases = _case_aliases(root, before_files, current_files)
    additions = set() if (cp_truncated or cur_truncated) else current_files.keys() - set(aliases.values())
    all_rels = sorted(before_files.keys() | additions)
    for rel in all_rels:
        if _should_ignore_rel(root, rel, is_git=False):
            continue
        disp = _display_rel(root, rel, multi_ws)
        target = _safe_target_path(root, rel)
        if target is None:
            skipped.append(disp)
            warnings.append(f"路径不安全或包含符号链接，已跳过：{disp}")
            blocked_rels.add(rel)
            partial = True
            continue
        in_before = rel in before_files
        cur_state = _capture_path_state(target)
        case_from = aliases.get(rel)
        in_now = (case_from or rel) in current_files and cur_state["kind"] == "file"

        if in_before and in_now:
            b = before_files[rel]
            if b.get("skipped"):
                try:
                    st = io_path(target).stat()
                    if int(st.st_size) == int(b.get("size", -1)) and int(st.st_mtime_ns) == int(b.get("mtimeNs", -1)):
                        continue
                except OSError:
                    pass
                skipped.append(disp)
                warnings.append(f"文件超过快照限制，未自动回滚：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            if cur_state["kind"] == "unreadable":
                skipped.append(disp)
                warnings.append(f"读取当前文件失败：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            small_raw: bytes | None = None
            if _normalize_rel(rel).lower() in _EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
                try:
                    small_raw = io_path(target).read_bytes()
                except OSError:
                    small_raw = None
            if _is_ephemeral_mcp_file(root, rel, raw=small_raw):
                continue
            b_mode = b.get("mode")
            unchanged = cur_state.get("sha256") == b.get("sha256") and _posix_mode_matches(target, b_mode)
            if case_from:
                # A directory rename or simultaneous content replacement cannot
                # be completed with a single basename-only rename.
                if (not unchanged or case_from.rpartition("/")[0] != rel.rpartition("/")[0]
                        or (rel, case_from) not in ((attr_ctx or {}).get("toolInfo") or {}).get("renamePairs", ())):
                    msg = f"无法单独恢复文件名大小写，已保留当前文件：{case_from}"
                    skipped.append(disp)
                    warnings.append(msg)
                    conflicts.append({"path": disp, "rel": rel, "reason": "case_rename_conflict", "detail": msg})
                    blocked_rels.add(rel)
                    partial = True
                    continue
            elif unchanged and not _verified_before_differs(rel, cur_state, attr_ctx):
                continue
            decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b.get("blob") or "")
            ok_pre, _ = _verify_blob_readable(run_dir, blob_id, expected_size=b.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，已跳过：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _backup_approved_version(run_dir, target, rel, "restored", cur_state)
            except OSError as exc:
                skipped.append(disp)
                err_msg = f"备份当前文件失败 {disp}：{exc}"
                warnings.append(err_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            if case_from:
                bk["caseFrom"] = case_from
            writes.append({
                "rel": rel,
                "disp": disp,
                "blob": blob_id,
                "expectedSize": b.get("size"),
                "desiredSha256": b.get("sha256") or blob_id,
                "desiredSize": b.get("size"),
                "mode": b_mode,
                "gitExecOnly": False,
                "backup": bk,
                "plannedDiskState": bk["plannedDiskState"],
            })
        elif in_before and not in_now:
            b = before_files[rel]
            if b.get("skipped") or not b.get("blob"):
                skipped.append(disp)
                warnings.append(f"缺失文件原超出快照限制，无法恢复：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b.get("blob") or "")
            ok_pre, _ = _verify_blob_readable(run_dir, blob_id, expected_size=b.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，无法恢复：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _backup_approved_version(run_dir, target, rel, "restored", cur_state)
            except OSError as exc:
                skipped.append(disp)
                err_msg = f"备份恢复位置失败 {disp}：{exc}"
                warnings.append(err_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            writes.append({
                "rel": rel,
                "disp": disp,
                "blob": blob_id,
                "expectedSize": b.get("size"),
                "desiredSha256": b.get("sha256") or blob_id,
                "desiredSize": b.get("size"),
                "mode": b.get("mode"),
                "gitExecOnly": False,
                "backup": bk,
                "plannedDiskState": bk["plannedDiskState"],
            })
        elif not in_before and in_now:
            small_raw = None
            if _normalize_rel(rel).lower() in _EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
                try:
                    small_raw = io_path(target).read_bytes()
                except OSError:
                    small_raw = None
            if _is_ephemeral_mcp_file(root, rel, raw=small_raw):
                continue
            decision, attr_msg = _evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _backup_approved_version(run_dir, target, rel, "removed", cur_state)
            except OSError as exc:
                skipped.append(disp)
                err_msg = f"备份本轮新建文件失败 {disp}：{exc}"
                warnings.append(err_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "backup_failed", "detail": err_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            deletions.append({
                "rel": rel,
                "disp": disp,
                "backup": bk,
                "plannedDiskState": bk["plannedDiskState"],
            })

    if _use_verified_before_images(writes, deletions, attr_ctx, skipped, warnings, conflicts, blocked_rels):
        partial = True

    if _ensure_blocking_parent_deletions(
        run_dir,
        root,
        writes,
        deletions,
        skipped,
        warnings,
        conflicts,
        blocked_rels=blocked_rels,
        attr_ctx=attr_ctx,
        multi_ws=multi_ws,
    ):
        partial = True

    writes, deletions, val_partial = _validate_and_prune_plan_backups(
        run_dir,
        root,
        writes,
        deletions,
        skipped,
        warnings,
        conflicts,
        blocked_rels=blocked_rels,
        multi_ws=multi_ws,
    )
    if val_partial:
        partial = True

    _attach_planned_post_rewind_states(writes, deletions)
    planned_entries = [item["backup"] for item in deletions] + [item["backup"] for item in writes]
    return {
        "root": str(root),
        "mode": "fs",
        "multiWs": multi_ws,
        "deletions": deletions,
        "writes": writes,
        "skipped": skipped,
        "warnings": warnings,
        "conflicts": conflicts,
        "blockedRels": sorted(blocked_rels),
        "partial": partial,
        "plannedBackup": {"root": str(root), "entries": planned_entries},
    }


def _dir_has_unexpected_files(root: Path, dir_target: Path, allowed_delete_keys: set[str]) -> list[str]:
    """检查待替换为普通文件的目录中是否存在不在计划删除集合内的额外文件。"""
    unexpected: list[str] = []
    if not io_path(dir_target).is_dir() or _is_link_or_junction(dir_target):
        return unexpected
    root_res = resolve_path(root)
    for base, dirs, names in os.walk(str(dir_target), followlinks=False):
        base_p = Path(base)
        for dname in list(dirs):
            full_d = base_p / dname
            if _is_link_or_junction(full_d):
                try:
                    unexpected.append(full_d.relative_to(root_res).as_posix())
                except ValueError:
                    unexpected.append(dname)
                dirs.remove(dname)
        for fname in names:
            full_f = base_p / fname
            try:
                rel = full_f.relative_to(root_res).as_posix()
            except ValueError:
                unexpected.append(fname)
                continue
            if _rel_key(rel) not in allowed_delete_keys:
                unexpected.append(rel)
    return unexpected


def _execute_workspace_plan(run_dir: Path, plan: dict[str, Any]) -> dict[str, Any]:
    """在单检出目录短锁保护下复核版本，再两阶段执行工作区回滚并记录实际回滚后状态。"""
    root = Path(plan["root"])
    multi_ws = bool(plan.get("multiWs"))
    restored: list[str] = []
    removed: list[str] = []
    skipped: list[str] = list(plan.get("skipped") or [])
    warnings: list[str] = list(plan.get("warnings") or [])
    conflicts: list[dict[str, Any]] = list(plan.get("conflicts") or [])
    partial = bool(plan.get("partial"))
    executed_backups: list[dict[str, Any]] = []
    skipped_set = set(skipped)

    def _record_skip(rel: str, disp: str, reason: str, msg: str) -> None:
        nonlocal partial
        partial = True
        if disp not in skipped_set:
            skipped.append(disp)
            skipped_set.add(disp)
        if msg not in warnings:
            warnings.append(msg)
        conflicts.append({"path": disp, "rel": rel, "reason": reason, "detail": msg})

    raw_deletions = list(plan.get("deletions") or ())
    raw_writes = list(plan.get("writes") or ())
    if not raw_deletions and not raw_writes:
        return {
            "restored": restored,
            "removed": removed,
            "skipped": skipped,
            "warnings": warnings,
            "conflicts": conflicts,
            "partial": partial,
            "backup": {"root": str(root), "entries": executed_backups},
        }

    # 仅获取本检出目录短时文件锁（绝不占全局 workbench._lock）
    lock_path = W.writer_lock_path(root, canonical=True)
    with FileLock(lock_path, timeout=5.0) as locked:
        if not locked:
            for item in raw_deletions + raw_writes:
                _record_skip(
                    item["rel"],
                    item["disp"],
                    "checkout_busy",
                    f"工作区正被其他写入占用，已保留当前文件：{item['disp']}",
                )
            return {
                "restored": restored,
                "removed": removed,
                "skipped": skipped,
                "warnings": warnings,
                "conflicts": conflicts,
                "partial": True,
                "backup": {"root": str(root), "entries": executed_backups},
            }

        # 提交前最终核验：捕获规划完成到落盘之间发生的外部或他会话保存，以及备份损坏
        commit_blocked: set[str] = set(plan.get("blockedRels") or ())
        verified_deletions: list[dict[str, Any]] = []
        for item in raw_deletions:
            rel = item["rel"]
            disp = item["disp"]
            target = _safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过删除：{disp}")
                commit_blocked.add(rel)
                continue
            ok_bk, bk_reason = _validate_backup_entry(run_dir, item.get("backup"))
            if not ok_bk:
                _record_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留当前文件：{disp}")
                commit_blocked.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _capture_path_state(target)
                matched, mismatch_reason = _path_state_matches(cur_state, planned_state)
                if not matched:
                    _record_skip(
                        rel,
                        disp,
                        f"changed_after_plan:{mismatch_reason}",
                        f"文件在规划完成后被外部修改，已保留当前内容：{disp}",
                    )
                    commit_blocked.add(rel)
                    continue
            verified_deletions.append(item)

        del_keys_now = {_rel_key(it["rel"]) for it in verified_deletions}
        verified_writes: list[dict[str, Any]] = []
        for item in raw_writes:
            rel = item["rel"]
            disp = item["disp"]
            target = _safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过还原：{disp}")
                commit_blocked.add(rel)
                continue
            ok_bk, bk_reason = _validate_backup_entry(run_dir, item.get("backup"))
            if not ok_bk:
                _record_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留当前文件：{disp}")
                commit_blocked.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _capture_path_state(target)
                matched, mismatch_reason = _path_state_matches(cur_state, planned_state)
                if not matched:
                    _record_skip(
                        rel,
                        disp,
                        f"changed_after_plan:{mismatch_reason}",
                        f"文件在规划完成后被外部修改，已保留当前内容：{disp}",
                    )
                    commit_blocked.add(rel)
                    continue
                if cur_state.get("kind") == "dir":
                    extra_in_dir = _dir_has_unexpected_files(root, target, del_keys_now)
                    if extra_in_dir:
                        _record_skip(
                            rel,
                            disp,
                            "dir_has_unattributed_files",
                            f"同名目录内存在未归属或新增文件（{extra_in_dir[0]}），已保留当前目录：{disp}",
                        )
                        commit_blocked.add(rel)
                        continue
            verified_writes.append(item)

        if commit_blocked:
            verified_writes, verified_deletions, prune_partial = _validate_and_prune_plan_backups(
                run_dir,
                root,
                verified_writes,
                verified_deletions,
                skipped,
                warnings,
                conflicts,
                blocked_rels=commit_blocked,
                multi_ws=multi_ws,
            )
            if prune_partial:
                partial = True

        # 阶段一：全部删除（深路径优先），清退空目录与同名占位文件
        sorted_deletions = sorted(
            verified_deletions,
            key=lambda item: (-len(Path(item["rel"]).parts), -len(item["rel"]), item["rel"]),
        )
        deleted_rels_executed: set[str] = set()
        failed_during_exec: set[str] = set()
        for item in sorted_deletions:
            rel = item["rel"]
            disp = item["disp"]
            target = _safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过删除：{disp}")
                failed_during_exec.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _capture_path_state(target)
                matched, mismatch_reason = _path_state_matches(cur_state, planned_state)
                if not matched:
                    _record_skip(
                        rel,
                        disp,
                        f"changed_mid_exec:{mismatch_reason}",
                        f"删除前检测到文件已被外部修改，已保留当前内容：{disp}",
                    )
                    failed_during_exec.add(rel)
                    continue
            io_t = io_path(target)
            if not io_t.is_file():
                continue
            try:
                io_t.unlink()
                _prune_empty_parents(target, root)
                executed_backups.append(copy.deepcopy(item["backup"]))
                removed.append(disp)
                deleted_rels_executed.add(rel)
            except OSError as exc:
                _record_skip(rel, disp, "delete_failed", f"删除文件失败 {disp}：{exc}")
                failed_during_exec.add(rel)

        # 阶段二：全部写入（浅路径优先，必要时清理已空同名目录并创建父目录）
        sorted_writes = sorted(
            verified_writes,
            key=lambda item: (len(Path(item["rel"]).parts), item["rel"]),
        )
        for item in sorted_writes:
            rel = item["rel"]
            disp = item["disp"]
            blocker = next((f for f in failed_during_exec if _paths_conflict_hierarchy(rel, f)), None)
            if blocker is not None:
                _record_skip(
                    rel,
                    disp,
                    "blocked_by_failed_delete",
                    f"前置路径未清理（{_display_rel(root, blocker, multi_ws)}），已跳过还原：{disp}",
                )
                continue
            target = _safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过还原：{disp}")
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _capture_path_state(target)
                ancestor_deleted = any(_is_ancestor_rel(d, rel) for d in deleted_rels_executed)
                was_dir_cleared = planned_state.get("kind") == "dir" and cur_state.get("kind") in {"absent", "dir"}
                if not ancestor_deleted and not was_dir_cleared:
                    matched, mismatch_reason = _path_state_matches(cur_state, planned_state)
                    if not matched:
                        _record_skip(
                            rel,
                            disp,
                            f"changed_mid_exec:{mismatch_reason}",
                            f"写入前检测到文件已被外部修改，已保留当前内容：{disp}",
                        )
                        continue
            io_t = io_path(target)
            try:
                is_dir_now = io_t.is_dir()
            except NotADirectoryError:
                is_dir_now = False
            if is_dir_now and not _is_link_or_junction(target):
                try:
                    io_t.rmdir()
                except OSError as exc:
                    _record_skip(rel, disp, "dir_not_empty", f"同名目录非空，无法还原为文件 {disp}：{exc}")
                    continue
            try:
                case_from = item["backup"].get("caseFrom")
                if case_from:
                    target = _case_destination(root, case_from, rel)
                if case_from and _case_rename_only(item["backup"]):
                    os.rename(io_path(root / case_from), io_path(target))
                elif item.get("desiredBytes") is not None:
                    _atomic_write_bytes(target, item["desiredBytes"], mode=item.get("mode"))
                elif item.get("blob"):
                    _atomic_write_from_blob(
                        run_dir,
                        str(item["blob"]),
                        target,
                        mode=item.get("mode"),
                        expected_size=item.get("expectedSize"),
                    )
                elif item.get("fromGitHead"):
                    desired = _git_read_blob_worktree_bytes(root, str(item["fromGitHead"]), rel)
                    if desired is None:
                        _record_skip(rel, disp, "missing_git_blob", f"缺少回滚前 Git 快照数据，已跳过：{disp}")
                        continue
                    _atomic_write_bytes(target, desired, mode=item.get("mode"))
                else:
                    _record_skip(rel, disp, "missing_snapshot", f"缺少回滚前快照数据，已跳过：{disp}")
                    continue
                bk_entry = copy.deepcopy(item["backup"])
                bk_entry["gitExecOnly"] = bool(item.get("gitExecOnly"))
                executed_backups.append(bk_entry)
                restored.append(disp)
            except OSError as exc:
                _record_skip(rel, disp, "write_failed", f"还原文件失败 {disp}：{exc}")

        # Keep the version actually written by this plan. A subsequent editor
        # save must never become the version undo is allowed to overwrite.
        for entry in executed_backups:
            rel = entry["rel"]
            expected = entry["expectedPostRewindState"]
            entry["postRewindState"] = expected
            target = _safe_target_path(root, rel)
            if target is None or not _path_state_matches(
                _capture_path_state(target), expected, git_exec_only=bool(entry.get("gitExecOnly"))
            )[0]:
                partial = True
                disp = _display_rel(root, rel, multi_ws)
                msg = f"撤回执行后文件已发生变化，已保留当前内容：{disp}"
                warnings.append(msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "changed_after_write", "detail": msg})

    if plan.get("mode") == "git":
        try:
            W._invalidate_git_changes_cache({"path": str(root)})
        except Exception:
            pass

    return {
        "restored": restored,
        "removed": removed,
        "skipped": skipped,
        "warnings": warnings,
        "conflicts": conflicts,
        "partial": partial,
        "backup": {"root": str(root), "entries": executed_backups},
    }


def _plan_workspaces_rollback(
    run_dir: Path,
    checkpoint: dict[str, Any] | None,
    *,
    restore_files: bool,
    cid: str = "",
    thread: dict[str, Any] | None = None,
    events_path: Path | None = None,
    cut_offset: int = 0,
    run_id: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, list[dict[str, Any]]]:
    if not restore_files:
        return [], {
            "status": "no_changes",
            "restored": [],
            "removed": [],
            "skipped": [],
            "warnings": [],
        }, []
    if checkpoint is None:
        return [], {
            "status": "no_checkpoint",
            "restored": [],
            "removed": [],
            "skipped": [],
            "warnings": ["该历史轮次没有保存回合前文件快照，仅撤回对话记录，未修改磁盘文件。"],
        }, []

    ws_list = [ws for ws in (checkpoint.get("workspaces") or []) if isinstance(ws, dict) and ws.get("root")]
    multi_ws = len(ws_list) > 1
    plans: list[dict[str, Any]] = []
    planned_backups: list[dict[str, Any]] = []
    for ws_cp in ws_list:
        ws_root = Path(ws_cp["root"])
        attr_ctx = _build_workspace_attribution_context(
            run_dir,
            ws_root,
            checkpoint,
            cid=cid,
            thread=thread,
            events_path=events_path,
            cut_offset=cut_offset,
            run_id=run_id,
        )
        if ws_cp.get("mode") == "git":
            plan = _plan_git_workspace_rollback(run_dir, ws_cp, multi_ws=multi_ws, attr_ctx=attr_ctx)
        else:
            plan = _plan_fs_workspace_rollback(run_dir, ws_cp, multi_ws=multi_ws, attr_ctx=attr_ctx)
        plans.append(plan)
        if plan["plannedBackup"]["entries"]:
            planned_backups.append(plan["plannedBackup"])
    return plans, None, planned_backups


def _execute_workspaces_rollback(
    run_dir: Path,
    plans: list[dict[str, Any]],
    early_summary: dict[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if early_summary is not None:
        return early_summary, []
    restored: list[str] = []
    removed: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []
    conflicts: list[dict[str, Any]] = []
    file_backups: list[dict[str, Any]] = []
    any_partial = False

    for plan in plans:
        res = _execute_workspace_plan(run_dir, plan)
        restored.extend(res["restored"])
        removed.extend(res["removed"])
        skipped.extend(res["skipped"])
        warnings.extend(res["warnings"])
        conflicts.extend(res.get("conflicts") or [])
        if res["partial"]:
            any_partial = True
        if res["backup"]["entries"]:
            file_backups.append(res["backup"])

    if any_partial or skipped:
        status = "partial"
    elif restored or removed:
        status = "rolled_back"
    else:
        status = "no_changes"

    summary: dict[str, Any] = {
        "status": status,
        "restored": restored,
        "removed": removed,
        "skipped": skipped,
        "warnings": warnings,
    }
    if conflicts:
        summary["conflicts"] = conflicts
    return summary, file_backups


def _rollback_workspaces(run_dir: Path, checkpoint: dict[str, Any] | None, *, restore_files: bool) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    plans, early_summary, _ = _plan_workspaces_rollback(run_dir, checkpoint, restore_files=restore_files)
    return _execute_workspaces_rollback(run_dir, plans, early_summary)


# ---------------------------------------------------------------------------
# 进程活跃判断、停止等待、单会话锁与下游分叉保护
# ---------------------------------------------------------------------------


@contextmanager
def _session_launch_lock(run_dir: Path, *, timeout: float | None = None):
    """仅占用单会话 `launch.lock`（绝不持有全局 `workbench._lock`），避免阻塞无关会话写操作或回调互锁。"""
    wait_sec = float(getattr(W, "_LAUNCH_LOCK_TIMEOUT", 10.0) if timeout is None else timeout)
    gate = FileLock(run_dir / "launch.lock", timeout=wait_sec)
    if not gate.acquire():
        yield False
        return
    try:
        yield True
    finally:
        gate.release()


def _assert_forks_allow_cut(
    cid: str,
    cut_offset: int,
    scanned_lines: list[tuple[int, int, dict[str, Any] | None]],
) -> None:
    """若存在引用被截断前缀的下游 `forkOf` 子分支，撤回前直接返回清晰 409 拒绝破坏下游分支。"""
    threads = (W.registry().get("threads") or {})
    for tid, th in threads.items():
        if tid == cid or not isinstance(th, dict) or th.get("deletionPending"):
            continue
        fk = th.get("forkOf")
        if not isinstance(fk, dict) or fk.get("conversationId") != cid:
            continue
        fk_before = fk.get("before")
        if not isinstance(fk_before, int) or fk_before <= 0:
            continue
        if cut_offset < fk_before:
            raise W.Problem(
                "fork_prefix_protected",
                "该轮次已被下游分支会话引用，无法撤回分叉点及之前的历史",
                409,
            )
        for pos, length, _ in scanned_lines:
            if pos < fk_before and pos + length > cut_offset:
                raise W.Problem(
                    "fork_prefix_protected",
                    "该轮次已被下游分支会话引用，无法撤回分叉点及之前的历史",
                    409,
                )


def _sync_downstream_fork_generations(
    cid: str,
    *,
    max_preserved_offset: int,
    old_generations: set[str],
    new_generation: str,
) -> list[dict[str, Any]]:
    """截断或恢复 `events.jsonl` 后，原子同步所有前缀完整保留的下游 `forkOf` 子分支代际号。"""
    updates: list[dict[str, Any]] = []

    def _update(data):
        threads = data.get("threads") or {}
        for tid, th in threads.items():
            if tid == cid or not isinstance(th, dict) or th.get("deletionPending"):
                continue
            fk = th.get("forkOf")
            if not isinstance(fk, dict) or fk.get("conversationId") != cid:
                continue
            fk_before = fk.get("before")
            if not isinstance(fk_before, int) or fk_before < 0 or fk_before > max_preserved_offset:
                continue
            cur_gen = str(fk.get("generation") or "")
            if fk_before == 0 or not old_generations or cur_gen in old_generations:
                if cur_gen != new_generation:
                    fk["generation"] = new_generation
                    updates.append({
                        "childId": tid,
                        "before": fk_before,
                        "previousGeneration": cur_gen,
                        "newGeneration": new_generation,
                    })

    W.change_registry(_update)
    return updates


def _sync_conversation_record_safe(run_dir: Path) -> None:
    try:
        from . import conversation_record as _CR

        _CR.sync_after_history_rewrite(run_dir)
    except Exception:
        pass


def _assert_rewind_allowed(thread: dict[str, Any]) -> None:
    if thread.get("subtaskOf"):
        raise W.Problem("managed_child", "子任务会话只供审查，不能直接撤回", 403)
    if thread.get("readonlyEvidence"):
        raise W.Problem("readonly_evidence", "只读证据会话不支持撤回操作", 403)
    if thread.get("scheduledPlanId") or thread.get("scheduledRun"):
        raise W.Problem("scheduled_managed", "定时任务会话不支持撤回操作", 403)
    if thread.get("archived"):
        raise W.Problem("archived_conversation", "已归档会话不支持撤回操作，请先恢复会话", 403)


def _is_run_active(run_dir: Path, sv: Any) -> bool:
    if sv is not None and hasattr(sv, "_active_proc"):
        try:
            proc = sv._active_proc(run_dir)
            if proc is not None and proc.poll() is None:
                return True
        except Exception:
            pass
    try:
        return bool(W.RT.status(run_dir).get("active"))
    except Exception:
        return False


def _current_generation(events_path: Path) -> str:
    if not io_path(events_path).is_file():
        return "empty"
    _, _, meta = EI.page(events_path, limit=1, tail=True, background_verify=False)
    return str(meta.get("generation") or "empty")


def _resolve_attachment_meta(thread: dict[str, Any], attachment_ids: Any) -> list[dict[str, Any]]:
    if not isinstance(attachment_ids, list) or not attachment_ids:
        return []
    att_map = thread.get("attachments") if isinstance(thread.get("attachments"), dict) else {}
    out: list[dict[str, Any]] = []
    for aid in attachment_ids:
        if not isinstance(aid, str) or not aid:
            continue
        meta = att_map.get(aid)
        if isinstance(meta, dict):
            out.append({
                k: meta[k]
                for k in ("id", "name", "mime", "size", "kind", "file")
                if k in meta
            } or {"id": aid})
        else:
            out.append({"id": aid})
    return out


def _cancel_all_waiting_queued(run_dir: Path, *, code: str = "rewound", error: str = "会话已撤回，排队消息已取消") -> None:
    """原子取消并清理所有待执行排队输入，防止正在停止的进程退出后立即触发 `_run_pending`。"""
    with FileLock(run_dir / "pending.lock"):
        for path in OPS.waiting_inputs(run_dir):
            try:
                rec = json.loads(read_text(path))
            except Exception:
                rec = {}
            req = rec.get("request") if isinstance(rec, dict) else {}
            if not isinstance(req, dict):
                req = {}
            req_id = req.get("_request_id")
            if req_id:
                try:
                    OPS.finish(
                        W.P.data_root(),
                        req_id,
                        409,
                        OPS.followup_receipt(req, {"ok": False, "code": 409, "out": {"code": code, "error": error}}),
                        "not_dispatched",
                    )
                except Exception:
                    pass
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def _cancel_single_queued(thread: dict[str, Any], run_dir: Path, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """`target == "queued"` 分支：锁定 `pending.lock`，安全取消等待中的排队输入而不影响运行中回合或磁盘。"""
    req_filter = str(body.get("requestId") or "").strip()
    with FileLock(run_dir / "pending.lock"):
        waiting = OPS.waiting_inputs(run_dir)
        candidates: list[tuple[Path, dict[str, Any]]] = []
        for p in waiting:
            try:
                rec = json.loads(read_text(p))
            except Exception:
                continue
            if not isinstance(rec, dict) or rec.get("cancelled") is True:
                continue
            if rec.get("kind") not in {"say", "interrupt"}:
                continue
            candidates.append((p, rec))

        chosen: tuple[Path, dict[str, Any]] | None = None
        if req_filter:
            for item in candidates:
                rid = str((item[1].get("request") or {}).get("_request_id") or "").strip()
                if rid == req_filter:
                    chosen = item
                    break
        elif candidates:
            chosen = candidates[-1]

        if chosen is None:
            claimed = run_dir / "pending-after.claimed.json"
            result_f = run_dir / "pending-after.result.json"
            if io_path(claimed).is_file() and not io_path(result_f).is_file():
                raise W.Problem("queued_already_claimed", "排队中的消息已被抢占开始执行，无法按排队态撤回", 409)
            raise W.Problem("no_queued_message", "当前没有等待执行的排队消息", 409)

        target_path, rec = chosen
        req = rec.get("request") if isinstance(rec.get("request"), dict) else {}
        restored_text = str(req.get("text") or "")
        restored_attachments = _resolve_attachment_meta(thread, req.get("attachment_ids"))
        req_id = req.get("_request_id")

        # 确认目标文件尚未被抢占改名，直接安全移除；若移除的是队首且队尾仍有项，维持 FIFO 队首
        try:
            target_path.unlink()
        except FileNotFoundError as exc:
            raise W.Problem("queued_already_claimed", "排队中的消息已被抢占开始执行", 409) from exc

        remaining = OPS.waiting_inputs(run_dir)
        head_path = run_dir / OPS.PENDING_HEAD
        if not head_path.is_file() and remaining:
            try:
                os.replace(remaining[0], head_path)
            except OSError:
                pass

        if req_id:
            try:
                OPS.finish(
                    W.P.data_root(),
                    req_id,
                    409,
                    OPS.followup_receipt(
                        req,
                        {"ok": False, "code": 409, "out": {"code": "rewound_queued", "error": "用户已撤回排队中的消息"}},
                    ),
                    "not_dispatched",
                )
            except Exception:
                pass

    return 200, {
        "ok": True,
        "cancelledQueued": True,
        "restoredText": restored_text,
        "restoredAttachments": restored_attachments,
    }


def _stop_running_for_rewind(thread: dict[str, Any], run_dir: Path, sv: Any, *, timeout_sec: float = STOP_WAIT_TIMEOUT_SEC) -> None:
    """停止正在运行的回合，取消活跃子任务/暖池，并在有限时间内等待进程退出（全程无外层全局锁）。"""
    from .workbench_parts.workspace_routes import _stop_thread_run

    # 先清理排队消息，避免当前进程退出时立刻触发下一条排队输入
    _cancel_all_waiting_queued(run_dir)

    try:
        _stop_thread_run(
            thread,
            run_dir,
            sv,
            why="用户撤回最后一条消息，停止当前运行",
            after_turn=False,
            interrupt_model=True,
            cancel_reason="用户撤回最后一条消息",
        )
    except OSError as exc:
        raise W.Problem("stop_write_failed", f"无法写入停止信号（{exc}）", 503) from exc

    deadline = time.monotonic() + max(0.2, float(timeout_sec))
    while _is_run_active(run_dir, sv):
        if time.monotonic() >= deadline:
            raise W.Problem("stop_timeout", "停止当前运行超时，请稍后重试撤回", 409)
        time.sleep(STOP_POLL_INTERVAL_SEC)


def _strip_cli_ext_sid_from_session(session_data: dict[str, Any], rewound_engine: str = "") -> bool:
    """从恢复后的 `session.json` 中清除全部外部 CLI 历史会话 ID 并标记 `cliRewindNeedsContext`。"""
    changed = False
    is_cli_bound = False
    for key in ("engineBinding", "cliEngineBinding"):
        eb = session_data.get(key)
        if isinstance(eb, dict):
            if eb.get("kind") == "cli" or (key == "cliEngineBinding" and eb.get("engine")):
                is_cli_bound = True
            if eb.pop("externalSessionId", None):
                changed = True
            nested_ext = eb.get("externalSessions")
            if isinstance(nested_ext, dict):
                if any(v for v in nested_ext.values()):
                    changed = True
                eb.pop("externalSessions", None)
    top_ext = session_data.get("externalSessions")
    if isinstance(top_ext, dict):
        if any(v for v in top_ext.values()):
            changed = True
        session_data.pop("externalSessions", None)
    wm = session_data.get("engineWatermarks")
    if isinstance(wm, dict):
        for k in [k for k in list(wm.keys()) if str(k).startswith("cli:") or (rewound_engine and k == f"cli:{rewound_engine}")]:
            wm.pop(k, None)
    if changed or is_cli_bound:
        session_data["cliRewindNeedsContext"] = True
    return changed


def _refresh_thread_diff_summary(cid: str, workspaces: list[dict[str, Any]] | None) -> None:
    """在文件回滚后刷新 `thread.lastDiffSummary`：Git 工作区只读重算，非 Git 工作区清空残留摘要。"""
    git_root = next(
        (ws.get("root") for ws in (workspaces or ()) if isinstance(ws, dict) and ws.get("mode") == "git" and ws.get("root")),
        None,
    )
    if not git_root or not io_path(Path(git_root)).is_dir() or not _is_git_repo_root(Path(git_root)):
        try:
            W.change_registry(
                lambda data: data["threads"][cid].pop("lastDiffSummary", None)
                if cid in data.get("threads", {})
                else None
            )
        except Exception:
            pass
        return
    root = Path(git_root)
    try:
        from . import change_history as _CH_RW

        imported_raw = _CH_RW.imported_paths_for_conversation(cid, str(root))
        ci_root = _CH_RW._path_is_case_insensitive(str(root))
        imported_lookup = {
            (_normalize_rel(p).casefold() if ci_root else _normalize_rel(p))
            for p in imported_raw
            if p
        }
        rc_b, br_b, _ = _git_run(root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = br_b.decode("utf-8", errors="replace").strip() if rc_b == 0 else "HEAD"
        rc_s, st_b, _ = _git_run(root, "status", "--porcelain=v1", "-uall", "-z")
        status_map = _parse_git_status_z(st_b) if rc_s == 0 else {}
        rc_n, num_b, _ = _git_run(root, "diff-index", "--numstat", "HEAD")
        if rc_n != 0:
            num_b = b""
        stats_by_path: dict[str, tuple[int, int]] = {}
        for ln in num_b.decode("utf-8", errors="replace").splitlines():
            parts = ln.split("\t")
            if len(parts) >= 3:
                a_n = int(parts[0]) if parts[0].isdigit() else 0
                d_n = int(parts[1]) if parts[1].isdigit() else 0
                p_k = parts[2].strip().replace("\\", "/")
                if _should_ignore_rel(root, p_k, is_git=True):
                    continue
                stats_by_path[p_k] = (a_n, d_n)
        genuine_files: list[dict[str, Any]] = []
        imported_files: list[dict[str, Any]] = []
        seen_paths: set[str] = set()
        added_total = 0
        deleted_total = 0
        for rel, xy in sorted(status_map.items()):
            if _should_ignore_rel(root, rel, is_git=True):
                continue
            seen_paths.add(rel)
            rel_key = _normalize_rel(rel).casefold() if ci_root else _normalize_rel(rel)
            a_n, d_n = stats_by_path.get(rel, (0, 0))
            st_code = "untracked" if xy == "??" else (xy.strip() or "M")
            is_imported = rel_key in imported_lookup and (
                xy == "??" or (d_n == 0 and st_code.startswith("A"))
            )
            if is_imported:
                imported_files.append({
                    "path": rel,
                    "status": "imported",
                    "added": 0,
                    "deleted": 0,
                })
                continue
            added_total += a_n
            deleted_total += d_n
            genuine_files.append({
                "path": rel,
                "status": st_code,
                "added": a_n,
                "deleted": d_n,
            })
        for p_k, (a_n, d_n) in stats_by_path.items():
            if p_k in seen_paths:
                continue
            p_key = _normalize_rel(p_k).casefold() if ci_root else _normalize_rel(p_k)
            if p_key in imported_lookup and d_n == 0:
                continue
            added_total += a_n
            deleted_total += d_n
        all_files = genuine_files + imported_files
        summary: dict[str, Any] = {
            "available": True,
            "filesChanged": len(genuine_files),
            "added": added_total,
            "removed": deleted_total,
            "branch": branch,
            "files": all_files[:20],
        }
        if imported_files:
            summary["importedCount"] = len(imported_files)
        W.change_registry(
            lambda data: data["threads"][cid].__setitem__("lastDiffSummary", summary)
            if cid in data.get("threads", {})
            else None
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 2. POST /api/v2/conversations/threads/<id>/rewind
# ---------------------------------------------------------------------------


def rewind_route(thread: dict[str, Any], body: Any, sv: Any) -> tuple[int, dict[str, Any]]:
    _assert_rewind_allowed(thread)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise W.Problem("invalid_arguments", "撤回请求体必须是 JSON 对象")

    target = body.get("target", "last_turn")
    if target not in ("last_turn", "queued"):
        raise W.Problem("invalid_arguments", "target 仅支持 last_turn 或 queued")

    if "restoreFiles" in body and body["restoreFiles"] is not None and type(body["restoreFiles"]) is not bool:
        raise W.Problem("invalid_arguments", "restoreFiles 必须是布尔值")
    if "stopIfRunning" in body and body["stopIfRunning"] is not None and type(body["stopIfRunning"]) is not bool:
        raise W.Problem("invalid_arguments", "stopIfRunning 必须是布尔值")

    cid = thread["id"]
    run_dir = sv._resolve_sid(cid) if sv is not None and hasattr(sv, "_resolve_sid") else None
    if run_dir is None or not io_path(Path(run_dir)).is_dir():
        raise W.Problem("not_found", "会话运行目录不存在", 404)
    run_dir = Path(run_dir)

    if target == "queued":
        return _cancel_single_queued(thread, run_dir, body)
    if "rewindId" in body and (not isinstance(body["rewindId"], str)
                               or not re.fullmatch(r"[0-9a-f]{16}", body["rewindId"])):
        raise W.Problem("invalid_arguments", "rewindId 应为 16 位小写十六进制字符串")

    # Reserve the ID before stopping anything or clearing queued input. A client
    # can recover with this ID even if the process dies before returning a reply.
    rewind_id = body.get("rewindId") or uuid.uuid4().hex[:16]
    backup_dir = _backups_dir(run_dir) / rewind_id
    if "rewindId" in body and _rewind_history_path(run_dir).is_file():
        history = W.read(_rewind_history_path(run_dir)) or {}
        records = history.get("rewinds") or [] if isinstance(history, dict) else []
        if any(r.get("rewindId") == rewind_id for r in records if isinstance(r, dict)):
            raise W.Problem("rewind_id_conflict", "该撤回标识已使用，未重复执行", 409)
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise W.Problem("rewind_id_conflict", "该撤回标识已使用，未重复执行", 409) from exc
    try:
        return _rewind_last_turn(thread, body, sv, run_dir, backup_dir)
    finally:
        # Only a reservation that never produced a backup can be removed.
        try:
            backup_dir.rmdir()
        except OSError:
            pass


def _rewind_last_turn(thread: dict[str, Any], body: dict[str, Any], sv: Any,
                      run_dir: Path, backup_dir: Path) -> tuple[int, dict[str, Any]]:
    cid = thread["id"]
    rewind_id = backup_dir.name
    restore_files = True if body.get("restoreFiles") is None else bool(body["restoreFiles"])
    stop_if_running = True if body.get("stopIfRunning") is None else bool(body["stopIfRunning"])
    expected_generation = str(body.get("expectedGeneration") or "").strip()
    expected_run_id = str(body.get("expectedRunId") or "").strip()

    events_path = run_dir / "events.jsonl"

    # 停止前先做轻量并发代际/轮次校验，防止旧页面误杀新轮次
    if expected_generation:
        cur_gen = _current_generation(events_path)
        if cur_gen != expected_generation:
            raise W.Problem("generation_conflict", "会话历史已发生变化，请刷新后重试撤回", 409)
    if expected_run_id:
        preview_turn = _locate_last_user_turn(events_path)
        running_rid = str(W.RT.read(run_dir).get("run_id") or "").strip()
        preview_rid = (preview_turn or {}).get("runId") or ""
        if expected_run_id not in {preview_rid, running_rid}:
            raise W.Problem("run_mismatch", "最后一条用户消息已变化，请刷新后重试撤回", 409)

    # 阶段 0：全程无外层全局锁停止运行中的子进程与暖池，避免阻塞无关会话或引发回调互锁
    stopped_running = False
    if _is_run_active(run_dir, sv):
        if not stop_if_running:
            raise W.Problem("active_run", "当前会话正在运行，请先停止或启用 stopIfRunning", 409)
        _stop_running_for_rewind(thread, run_dir, sv)
        stopped_running = True

    # 阶段 1：仅获取单会话 launch.lock + rewind.lock 串行化本会话写操作
    with _session_launch_lock(run_dir) as admitted:
        if not admitted:
            raise W.Problem("launch_busy", "会话正在启动，请稍后重试撤回", 409)
        if _is_run_active(run_dir, sv):
            raise W.Problem("active_run", "会话仍有运行尚未退出，请稍后重试", 409)

        with FileLock(run_dir / "rewind.lock"):
            fresh_thread = (W.registry().get("threads") or {}).get(cid)
            if not isinstance(fresh_thread, dict):
                raise W.Problem("not_found", "对话不存在", 404)
            if fresh_thread.get("deletionPending"):
                raise W.Problem("archive_cleanup_pending", "会话正在删除，无法撤回", 409)
            _assert_rewind_allowed(fresh_thread)

            # 再次清理残留排队与插话/控制文件
            _cancel_all_waiting_queued(run_dir)
            for residual in ("interrupt.json", "think.txt", "thinking.txt", "stream.txt"):
                try:
                    io_path(run_dir / residual).unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                from . import control as CTRL

                CTRL.clear(run_dir)
            except Exception:
                pass

            if expected_generation:
                cur_gen = _current_generation(events_path)
                if cur_gen != expected_generation:
                    raise W.Problem("generation_conflict", "会话历史已发生变化，请刷新后重试撤回", 409)

            scanned_lines = _scan_event_lines(events_path)
            turn_info = _locate_last_user_turn(events_path)
            if turn_info is None:
                raise W.Problem("nothing_to_rewind", "当前会话没有可撤回的用户消息", 409)

            rewound_run_id = turn_info["runId"]
            if expected_run_id and rewound_run_id and rewound_run_id != expected_run_id:
                raise W.Problem("run_mismatch", "最后一条用户消息已变化，请刷新后重试撤回", 409)

            checkpoint = load_turn_checkpoint(run_dir, rewound_run_id) if rewound_run_id else None
            pre_generation = _current_generation(events_path)
            had_events = io_path(events_path).is_file()

            # 计算精确截断偏移（必要时安全对齐到检查点偏移）
            cut_offset = int(turn_info["cutOffset"])
            if checkpoint is not None:
                cp_off = int(checkpoint.get("eventsOffset", cut_offset))
                if 0 <= cp_off < cut_offset:
                    raw_all = io_path(events_path).read_bytes() if had_events else b""
                    middle = raw_all[cp_off:cut_offset]
                    safe_align = True
                    for raw_ln in middle.splitlines():
                        if not raw_ln.strip():
                            continue
                        try:
                            obj = json.loads(raw_ln)
                        except Exception:
                            safe_align = False
                            break
                        if not isinstance(obj, dict):
                            safe_align = False
                            break
                        if rewound_run_id and str(obj.get("run_id") or "").strip() != rewound_run_id:
                            safe_align = False
                            break
                        if obj.get("act") not in _PRELUDE_ACTS:
                            safe_align = False
                            break
                    if safe_align:
                        cut_offset = cp_off

            # 阶段 2：下游 forkOf 分叉前置校验（若会截断已被子分支引用的前缀，直接 409 拒绝且零修改）
            _assert_forks_allow_cut(cid, cut_offset, scanned_lines)

            # 阶段 3：构建完整备份目录 + 预备份全部工作区 after-blobs，并落盘初始 manifest.json
            orig_events_bytes = io_path(events_path).read_bytes() if had_events else b""
            if had_events:
                _atomic_write_bytes(backup_dir / "events.jsonl", orig_events_bytes)

            session_path = run_dir / "session.json"
            had_session = io_path(session_path).is_file()
            existing_session: dict[str, Any] = {}
            if had_session:
                raw_sess = io_path(session_path).read_bytes()
                _atomic_write_bytes(backup_dir / "session.json", raw_sess)
                try:
                    parsed_sess = json.loads(raw_sess.decode("utf-8"))
                    if isinstance(parsed_sess, dict):
                        existing_session = parsed_sess
                except Exception:
                    existing_session = {}

            runtime_path = run_dir / "runtime.json"
            had_runtime = io_path(runtime_path).is_file()
            if had_runtime:
                _atomic_write_bytes(backup_dir / "runtime.json", io_path(runtime_path).read_bytes())

            task_md_path = run_dir / "task.md"
            had_task_md = io_path(task_md_path).is_file()
            if had_task_md:
                _atomic_write_bytes(backup_dir / "task.md", io_path(task_md_path).read_bytes())

            cur_reg_thread = copy.deepcopy((W.registry().get("threads") or {}).get(cid) or {})
            thread_meta_backup = {
                k: copy.deepcopy(cur_reg_thread[k])
                for k in (
                    "engineBinding",
                    "cliEngineBinding",
                    "externalSessions",
                    "engineWatermarks",
                    "cliRewindNeedsContext",
                    "lastDiffSummary",
                )
                if k in cur_reg_thread
            }

            # 仅只读规划并预备份 workspace after-blobs，此时绝不改写任何工作区文件
            ws_plans, early_file_summary, planned_file_changes = _plan_workspaces_rollback(
                run_dir,
                checkpoint,
                restore_files=restore_files,
                cid=cid,
                thread=fresh_thread,
                events_path=events_path,
                cut_offset=cut_offset,
                run_id=rewound_run_id,
            )

            manifest_path = backup_dir / "manifest.json"
            backup_hashes = {"events.jsonl": _sha256_bytes(orig_events_bytes)} if had_events else {}
            for name, present in (("session.json", had_session), ("runtime.json", had_runtime), ("task.md", had_task_md)):
                if present:
                    backup_hashes[name] = _sha256_file_stream(backup_dir / name)[0]
            manifest: dict[str, Any] = {
                "version": 2,
                "rewindId": rewind_id,
                "createdAt": time.time(),
                "conversationId": cid,
                "rewoundRunId": rewound_run_id,
                "restoreFiles": restore_files,
                "cutOffset": cut_offset,
                "preRewindGeneration": pre_generation,
                "postRewindGeneration": "",
                "postRewindSize": cut_offset if had_events else 0,
                "postRewindTotal": 0,
                "hadEvents": had_events,
                "hadSession": had_session,
                "hadRuntime": had_runtime,
                "hadTaskMd": had_task_md,
                "backupHashes": backup_hashes,
                "threadMeta": thread_meta_backup,
                "plannedFileChanges": planned_file_changes,
                "appliedFileChanges": [],
                "fileChanges": planned_file_changes,
                "skippedFileChanges": [],
                "forkUpdates": [],
                "status": "preparing",
                "undone": False,
            }
            atomic_json(manifest_path, manifest)

            # 阶段 4：先截断 events.jsonl（Windows 读句柄占锁时自动降级就地校验截断），失败时零工作区改动
            try:
                with FileLock(run_dir / "events.lock"):
                    if had_events:
                        prefix_bytes = orig_events_bytes[:cut_offset]
                        _write_events_bytes_safe(events_path, prefix_bytes, is_truncate=True)
                    else:
                        _write_events_bytes_safe(events_path, b"", is_truncate=False)
            except OSError as exc:
                shutil.rmtree(backup_dir, ignore_errors=True)
                _gc_orphan_blobs(run_dir)
                raise W.Problem(
                    "events_locked",
                    f"会话日志正被其他进程独占锁定，未修改任何磁盘文件，请稍后重试（{exc}）",
                    409,
                ) from exc

            _, post_total, new_meta = EI.page(events_path, limit=1, tail=True, background_verify=False)
            EI.count_snapshot(events_path)
            new_generation = str(new_meta.get("generation") or "empty")
            post_events_size = int(io_path(events_path).stat().st_size) if io_path(events_path).is_file() else 0

            # 同步更新所有未受影响下游 forkOf 子分支的 generation，确保其持续 200 OK
            fork_updates = _sync_downstream_fork_generations(
                cid,
                max_preserved_offset=cut_offset,
                old_generations={pre_generation} if pre_generation else set(),
                new_generation=new_generation,
            )

            # 立即更新并落盘 manifest.json（含完整预备份 fileChanges），即使后续磁盘回滚遇异常也能一键 /rewind/undo
            manifest.update({
                "postRewindGeneration": new_generation,
                "postRewindSize": post_events_size,
                "postRewindTotal": int(post_total),
                "forkUpdates": fork_updates,
                "status": "events_committed",
            })
            atomic_json(manifest_path, manifest)

            # 阶段 5：关闭旧外部 CLI 暖池，清空所有历史引擎 externalSessionId/externalSessions 并标记 cliRewindNeedsContext
            closed_pools: dict[str, bool] = {}
            try:
                from . import cli_warm_pool as _CWP

                closed_pools = _CWP.close_conversation_everywhere(cid, graceful=False) or {}
            except Exception:
                closed_pools = {}

            rewound_engine = str(turn_info.get("rewoundEngine") or "").strip().lower()
            cli_session_reset = False

            def _reset_cli_meta(data):
                nonlocal cli_session_reset
                th = (data.get("threads") or {}).get(cid)
                if not isinstance(th, dict):
                    return
                eb = th.get("engineBinding")
                ceb = th.get("cliEngineBinding")
                ext_map = th.get("externalSessions")
                wm_map = th.get("engineWatermarks")

                had_ext_sid = False

                if isinstance(eb, dict):
                    if eb.pop("externalSessionId", None):
                        had_ext_sid = True
                    eb_ext = eb.get("externalSessions")
                    if isinstance(eb_ext, dict):
                        if any(v for v in eb_ext.values()):
                            had_ext_sid = True
                        eb.pop("externalSessions", None)

                if isinstance(ceb, dict):
                    if ceb.pop("externalSessionId", None):
                        had_ext_sid = True
                    ceb_ext = ceb.get("externalSessions")
                    if isinstance(ceb_ext, dict):
                        if any(v for v in ceb_ext.values()):
                            had_ext_sid = True
                        ceb.pop("externalSessions", None)

                if isinstance(ext_map, dict):
                    if any(v for v in ext_map.values()):
                        had_ext_sid = True
                    th.pop("externalSessions", None)

                if isinstance(wm_map, dict):
                    for k in [k for k in list(wm_map.keys()) if str(k).startswith("cli:") or (rewound_engine and k == f"cli:{rewound_engine}")]:
                        wm_map.pop(k, None)
                    if not wm_map:
                        th.pop("engineWatermarks", None)

                is_cli_bound = bool(
                    (isinstance(eb, dict) and eb.get("kind") == "cli")
                    or (isinstance(ceb, dict) and (ceb.get("kind") == "cli" or ceb.get("engine")))
                )
                if had_ext_sid or any(closed_pools.values()):
                    cli_session_reset = True
                if had_ext_sid or is_cli_bound or any(closed_pools.values()):
                    th["cliRewindNeedsContext"] = True

            W.change_registry(_reset_cli_meta)

            # 恢复 session.json（优先检查点完整快照，无快照则由剩余 events.jsonl 重建）
            remaining_turns = int(turn_info["remainingTurns"])
            with FileLock(run_dir / "runtime.lock"), FileLock(run_dir / "state.lock"):
                restored_session: dict[str, Any] | None = None
                if checkpoint is not None:
                    if checkpoint.get("hasSessionSnapshot") and checkpoint.get("sessionBlob"):
                        raw_snap = _load_blob(run_dir, str(checkpoint["sessionBlob"]))
                        if raw_snap is not None:
                            try:
                                parsed_snap = json.loads(raw_snap.decode("utf-8"))
                                if isinstance(parsed_snap, dict):
                                    restored_session = parsed_snap
                            except Exception:
                                restored_session = None
                    if restored_session is None and not checkpoint.get("hasSessionSnapshot"):
                        # 第一轮之前尚无 session.json
                        try:
                            io_path(session_path).unlink(missing_ok=True)
                        except OSError:
                            pass
                        restored_session = None
                    elif restored_session is None:
                        restored_session = _rebuild_session_from_events(run_dir, existing_session, remaining_turns)
                else:
                    restored_session = _rebuild_session_from_events(run_dir, existing_session, remaining_turns)

                if restored_session is not None:
                    if _strip_cli_ext_sid_from_session(restored_session, rewound_engine):
                        cli_session_reset = True
                    if cli_session_reset or (
                        isinstance(cur_reg_thread.get("engineBinding"), dict)
                        and cur_reg_thread["engineBinding"].get("kind") == "cli"
                    ):
                        restored_session["cliRewindNeedsContext"] = True
                    atomic_json(session_path, restored_session)

                # 撤回至 0 轮时清空 task.md，避免下轮首次发送被 server._continue_unlocked 误判为采访回复
                if remaining_turns <= 0 and had_task_md:
                    try:
                        _atomic_write_bytes(task_md_path, b"\n")
                    except OSError:
                        pass

                # 清理 runtime.json 残留终态字段，避免前端误判为 failed/interrupted/waiting_approval
                if had_runtime:
                    try:
                        atomic_json(runtime_path, {"state": "idle"})
                    except OSError:
                        pass

            # 阶段 6：events.jsonl 已成功截断并落盘 manifest，现在执行两阶段磁盘文件回滚
            file_rollback, file_backup_changes = _execute_workspaces_rollback(
                run_dir, ws_plans, early_file_summary
            )

            # 阶段 6.5：将实际应用的文件回滚关联到 change_history 活动索引并写入持久日志（绝不删改历史 changes 原件）
            max_seq_at_rewind = 0
            try:
                from . import change_history as _CH_LINK

                rw_effect = _CH_LINK.record_rewind_effect(
                    cid,
                    rewind_id,
                    rewound_run_id,
                    restore_files=restore_files,
                    file_rollback_status=file_rollback.get("status"),
                    applied_file_changes=file_backup_changes,
                    skipped_file_changes=file_rollback.get("skipped") or [],
                    created_at=manifest["createdAt"],
                )
                if isinstance(rw_effect, dict):
                    max_seq_at_rewind = int(rw_effect.get("maxSeqAtRewind") or 0)
                    _append_rewind_journal(run_dir, rw_effect)
            except Exception:
                pass

            # 阶段 7：刷新 thread.lastDiffSummary（Git 重算 / 非 Git 清空）并同步刷新/重置 会话记录.md
            if checkpoint is not None and restore_files:
                _refresh_thread_diff_summary(cid, checkpoint.get("workspaces"))
            elif remaining_turns <= 0:
                _refresh_thread_diff_summary(cid, None)
            _sync_conversation_record_safe(run_dir)

            # 落盘最终撤销清单（区分计划与实际执行结果）并裁剪历史备份（最多保留 3 份）
            manifest.update({
                "appliedFileChanges": file_backup_changes,
                "fileChanges": file_backup_changes,
                "skippedFileChanges": list(file_rollback.get("skipped") or []),
                "conflicts": list(file_rollback.get("conflicts") or []),
                "fileRollbackStatus": file_rollback.get("status"),
                "maxSeqAtRewind": max_seq_at_rewind,
                "status": "committed",
            })
            atomic_json(manifest_path, manifest)
            _prune_backups(run_dir, keep=MAX_BACKUPS)

            return 200, {
                "ok": True,
                "rewindId": rewind_id,
                "restoredText": turn_info["restoredText"],
                "restoredAttachments": turn_info["restoredAttachments"],
                "generation": new_generation,
                "remainingTurns": remaining_turns,
                "stoppedRunning": stopped_running,
                "cliSessionReset": cli_session_reset,
                "fileRollback": file_rollback,
            }


# ---------------------------------------------------------------------------
# 3. POST /api/v2/conversations/threads/<id>/rewind/undo
# ---------------------------------------------------------------------------


def _reconstruct_legacy_post_rewind_state(
    root: Path,
    entry: dict[str, Any],
    ws_entries: list[dict[str, Any]],
    checkpoint: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """旧版清单（缺少 postRewindState）时，仅在能从已有检查点/记录可靠推导预期状态时返回状态，否则返回 None。"""
    rel = str(entry.get("rel") or "")
    action = str(entry.get("action") or "")
    if not rel:
        return None
    has_restored_descendant = any(
        isinstance(other, dict)
        and other.get("action") == "restored"
        and _is_ancestor_rel(rel, str(other.get("rel") or ""))
        for other in ws_entries
    )
    if action == "removed":
        if has_restored_descendant:
            return {"exists": True, "kind": "dir", "sha256": None, "size": 0, "mode": None}
        return {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None}

    if action == "restored" and isinstance(checkpoint, dict):
        try:
            root_key = _path_dedup_key(resolve_path(root))
        except OSError:
            root_key = _path_dedup_key(root)
        ws_cp = None
        for cand in checkpoint.get("workspaces") or ():
            if not isinstance(cand, dict) or not cand.get("root"):
                continue
            try:
                ck = _path_dedup_key(resolve_path(Path(str(cand["root"]))))
            except OSError:
                ck = _path_dedup_key(str(cand["root"]))
            if ck == root_key:
                ws_cp = cand
                break
        if isinstance(ws_cp, dict):
            if ws_cp.get("mode") == "fs":
                b = (ws_cp.get("files") or {}).get(rel)
                if isinstance(b, dict) and b.get("sha256"):
                    return {
                        "exists": True,
                        "kind": "file",
                        "sha256": b["sha256"],
                        "size": b.get("size"),
                        "mode": b.get("mode"),
                    }
            elif ws_cp.get("mode") == "git":
                b = (ws_cp.get("beforeDirty") or {}).get(rel)
                if isinstance(b, dict) and b.get("exists") and b.get("sha256"):
                    return {
                        "exists": True,
                        "kind": "file",
                        "sha256": b["sha256"],
                        "size": b.get("size"),
                        "mode": b.get("mode"),
                    }
                before_head = str(ws_cp.get("beforeHead") or "")
                if before_head:
                    ls_entry = _git_ls_tree_entry(root, before_head, rel)
                    if ls_entry is not None and ls_entry[1] == "blob" and ls_entry[0] in ("100644", "100755"):
                        head_bytes = _git_read_blob_worktree_bytes(root, before_head, rel)
                        if head_bytes is not None:
                            return {
                                "exists": True,
                                "kind": "file",
                                "sha256": _sha256_bytes(head_bytes),
                                "size": len(head_bytes),
                                "mode": 0o755 if ls_entry[0] == "100755" else 0o644,
                                "gitExecOnly": True,
                            }
    return None


def _entry_matches_pre_rollback_state(entry: dict[str, Any], cur_state: dict[str, Any]) -> bool:
    """判断路径当前磁盘状态是否仍处于回滚前状态（用于 events_committed 执行中断后的安全续恢）。"""
    if entry.get("existedBeforeRollback"):
        pre_sha = entry.get("afterSha256") or entry.get("afterBlob")
        if not pre_sha:
            return False
        pre_state = {
            "exists": True,
            "kind": "file",
            "sha256": pre_sha,
            "size": entry.get("afterSize"),
            "mode": entry.get("afterMode"),
        }
        return _path_state_matches(cur_state, pre_state)[0]
    planned_disk = entry.get("plannedDiskState")
    if isinstance(planned_disk, dict):
        return _path_state_matches(cur_state, planned_disk)[0]
    return _path_state_matches(
        cur_state,
        {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None},
    )[0]


def _read_undo_backups(backup_dir: Path, manifest: dict[str, Any]) -> dict[str, bytes]:
    """Check all required conversation backups before touching the live log."""
    blobs = {}
    for flag, name in (("hadEvents", "events.jsonl"), ("hadSession", "session.json"),
                       ("hadRuntime", "runtime.json"), ("hadTaskMd", "task.md")):
        if not manifest.get(flag):
            continue
        try:
            raw = io_path(backup_dir / name).read_bytes()
            digest = (manifest.get("backupHashes") or {}).get(name)
            if digest and _sha256_bytes(raw) != digest:
                raise OSError("备份内容校验失败")
            if name == "events.jsonl" and len(raw) <= int(manifest.get("cutOffset") or 0):
                raise OSError("缺少被撤回的会话记录")
        except OSError as exc:
            raise W.Problem("rewind_undo_backup_missing", f"无法使用撤回备份 {name}，已保留当前记录与文件：{exc}", 409) from exc
        blobs[name] = raw
    return blobs


def _restore_undo_conversation(cid: str, run_dir: Path, manifest: dict[str, Any],
                               backups: dict[str, bytes], expected_gen: str) -> dict[str, Any]:
    try:
        from . import cli_warm_pool as _CWP

        _CWP.close_conversation_everywhere(cid, graceful=False)
    except Exception:
        pass

    # 1. 恢复 events.jsonl（Windows 读句柄占锁时自动降级就地恢复），失败则不改动磁盘
    events_path = run_dir / "events.jsonl"
    restore_events_bytes = backups.get("events.jsonl", b"")
    try:
        with FileLock(run_dir / "events.lock"):
            _write_events_bytes_safe(events_path, restore_events_bytes, is_truncate=False)
    except OSError as exc:
        raise W.Problem(
            "events_locked",
            f"会话日志正被其他进程独占锁定，未修改任何磁盘文件，请稍后重试（{exc}）",
            409,
        ) from exc

    _, restored_total, restored_meta = EI.page(events_path, limit=1, tail=True, background_verify=False)
    EI.count_snapshot(events_path)
    restored_generation = str(restored_meta.get("generation") or "empty")
    restored_events_size = int(io_path(events_path).stat().st_size) if io_path(events_path).is_file() else 0

    # 同步更新下游 forkOf 子分支代际号，确保撤销撤回后所有下游子分支持续 200 OK
    old_fork_gens = {
        g
        for g in (
            expected_gen,
            str(manifest.get("preRewindGeneration") or ""),
            *(
                str(fu.get("newGeneration") or "")
                for fu in (manifest.get("forkUpdates") or ())
                if isinstance(fu, dict)
            ),
        )
        if g
    }
    _sync_downstream_fork_generations(
        cid,
        max_preserved_offset=restored_events_size,
        old_generations=old_fork_gens,
        new_generation=restored_generation,
    )

    # 2. 恢复 session.json、runtime.json、task.md 与 thread 元数据
    event_state = {
        "postRewindGeneration": restored_generation,
        "postRewindSize": restored_events_size,
        "postRewindTotal": int(restored_total),
    }
    if manifest.get("status") == "preparing":
        return event_state

    with FileLock(run_dir / "runtime.lock"), FileLock(run_dir / "state.lock"):
        for name in ("session.json", "runtime.json", "task.md"):
            if name in backups:
                _atomic_write_bytes(run_dir / name, backups[name])
            elif name != "task.md":
                io_path(run_dir / name).unlink(missing_ok=True)

    thread_meta = manifest.get("threadMeta") if isinstance(manifest.get("threadMeta"), dict) else {}

    def _restore_thread_meta(data):
        th = (data.get("threads") or {}).get(cid)
        if not isinstance(th, dict):
            return
        for key in (
            "engineBinding",
            "cliEngineBinding",
            "externalSessions",
            "engineWatermarks",
            "cliRewindNeedsContext",
            "lastDiffSummary",
        ):
            if key in thread_meta:
                th[key] = copy.deepcopy(thread_meta[key])
            else:
                th.pop(key, None)

    W.change_registry(_restore_thread_meta)
    return event_state


def undo_route(thread: dict[str, Any], body: Any, sv: Any) -> tuple[int, dict[str, Any]]:
    _assert_rewind_allowed(thread)
    if not isinstance(body, dict):
        raise W.Problem("invalid_arguments", "撤销撤回请求体必须是 JSON 对象")
    rewind_id = str(body.get("rewindId") or "").strip()
    if not _HEX_ID_RE.fullmatch(rewind_id):
        raise W.Problem("invalid_arguments", "请提供合法的 rewindId")

    cid = thread["id"]
    run_dir = sv._resolve_sid(cid) if sv is not None and hasattr(sv, "_resolve_sid") else None
    if run_dir is None or not io_path(Path(run_dir)).is_dir():
        raise W.Problem("not_found", "会话运行目录不存在", 404)
    run_dir = Path(run_dir)

    if _is_run_active(run_dir, sv):
        raise W.Problem("rewind_undo_expired", "会话正在运行，无法撤销撤回", 409)

    with _session_launch_lock(run_dir) as admitted:
        if not admitted:
            raise W.Problem("launch_busy", "会话正在启动，请稍后重试", 409)
        if _is_run_active(run_dir, sv):
            raise W.Problem("rewind_undo_expired", "会话正在运行，无法撤销撤回", 409)

        with FileLock(run_dir / "rewind.lock"):
            fresh_thread = (W.registry().get("threads") or {}).get(cid)
            if not isinstance(fresh_thread, dict):
                raise W.Problem("not_found", "对话不存在", 404)
            if fresh_thread.get("deletionPending"):
                raise W.Problem("archive_cleanup_pending", "会话正在删除，无法撤销撤回", 409)
            _assert_rewind_allowed(fresh_thread)

            backup_dir = _backups_dir(run_dir) / rewind_id
            manifest_path = backup_dir / "manifest.json"
            if not io_path(manifest_path).is_file():
                raise W.Problem("rewind_backup_not_found", "未找到对应的撤回备份或已过期", 404)
            try:
                manifest = json.loads(read_text(manifest_path))
            except Exception as exc:
                raise W.Problem("rewind_backup_corrupt", f"撤回备份损坏：{exc}", 409) from exc

            if not isinstance(manifest, dict) or manifest.get("undone") is True:
                raise W.Problem("rewind_undo_expired", "此次撤回已被撤销或已过期", 409)

            manifest_status = str(manifest.get("status") or "committed")
            progress = manifest.get("undoProgress") or {}
            backups = {} if progress else _read_undo_backups(backup_dir, manifest)
            events_path = run_dir / "events.jsonl"
            if manifest_status == "preparing":
                original = backups.get("events.jsonl")
                actual = io_path(events_path).read_bytes() if io_path(events_path).is_file() else None
                cut = manifest.get("cutOffset")
                if original is not None and actual != original:
                    if not isinstance(cut, int) or cut < 0 or actual != original[:cut]:
                        raise W.Problem("rewind_undo_expired", "会话日志与撤回截断点不一致，已保留当前记录", 409)
                    # The process stopped between the truncate and commit marker.
                    # No file operation has started in this state.
                    manifest_status = "cut_only"
                else:
                    return 409, {
                        "ok": False,
                        "code": "rewind_not_committed",
                        "error": "该撤回尚未提交，未对会话和文件生效，无需撤销。",
                        "rewindId": rewind_id,
                        "retryable": False,
                    }

            if OPS.waiting_inputs(run_dir):
                raise W.Problem("rewind_undo_expired", "会话已产生新的排队消息，此次撤回无法撤销", 409)

            if io_path(events_path).is_file():
                _, cur_total, cur_meta = EI.page(events_path, limit=1, tail=True, background_verify=False)
                cur_generation = str(cur_meta.get("generation") or "empty")
                cur_size = int(io_path(events_path).stat().st_size)
            else:
                cur_generation = "empty"
                cur_total = 0
                cur_size = 0
            event_state = progress or manifest
            expected_gen = str(event_state.get("postRewindGeneration") or "")
            expected_size = event_state.get("postRewindSize")
            expected_total = event_state.get("postRewindTotal")
            if manifest_status != "cut_only" and (
                cur_generation != expected_gen
                or (expected_size is not None and cur_size != int(expected_size))
                or (expected_total is not None and int(cur_total) != int(expected_total))
            ):
                raise W.Problem(
                    "rewind_undo_expired",
                    "撤回后会话已有新的消息或变化，此次撤回已过期无法撤销",
                    409,
                )

            is_interrupted = manifest_status == "events_committed"
            if progress:
                raw_ws_changes = progress.get("pending") or []
            elif manifest_status == "cut_only":
                raw_ws_changes = []
            elif is_interrupted:
                raw_ws_changes = manifest.get("plannedFileChanges") or manifest.get("fileChanges") or []
            elif "appliedFileChanges" in manifest:
                raw_ws_changes = manifest.get("appliedFileChanges") or []
            else:
                raw_ws_changes = manifest.get("fileChanges") or []
            ws_changes = [x for x in raw_ws_changes if isinstance(x, dict)]
            multi_ws = len(ws_changes) > 1

            rewound_run_id = str(manifest.get("rewoundRunId") or "").strip()
            checkpoint = load_turn_checkpoint(run_dir, rewound_run_id) if rewound_run_id else None

            # 0. 在恢复任何事件或文件前，按规范路径排序获取每检出目录短锁，并完成完整备份与文件冲突预检！
            lock_roots: list[Path] = []
            seen_lock_keys: set[str] = set()
            for ws_rec in ws_changes:
                raw_root = str(ws_rec.get("root") or "").strip()
                if not raw_root:
                    continue
                r_path = Path(raw_root)
                try:
                    rk = _path_dedup_key(resolve_path(r_path))
                except OSError:
                    rk = _path_dedup_key(r_path)
                if rk not in seen_lock_keys:
                    seen_lock_keys.add(rk)
                    lock_roots.append(r_path)
            lock_roots.sort(key=lambda p: _path_dedup_key(p))

            with ExitStack() as ws_locks:
                for l_root in lock_roots:
                    if io_path(l_root).is_dir():
                        fl = FileLock(W.writer_lock_path(l_root, canonical=True), timeout=5.0)
                        if not fl.acquire():
                            return 409, {
                                "ok": False,
                                "code": "checkout_busy",
                                "error": f"工作区 {l_root.name} 正在写入，未执行撤销撤回，请稍后重试。",
                                "rewindId": rewind_id,
                                "retryable": True,
                            }
                        ws_locks.callback(fl.release)

                missing_backups: list[dict[str, Any]] = []
                file_conflicts: list[dict[str, Any]] = []
                clean_paths: list[str] = []
                checked_workspaces: list[dict[str, Any]] = []

                for ws_rec in ws_changes:
                    root = Path(str(ws_rec.get("root") or ""))
                    entries = [e for e in (ws_rec.get("entries") or []) if isinstance(e, dict) and e.get("rel")]
                    if not entries:
                        continue
                    if not root or not io_path(root).is_dir():
                        file_conflicts.append({
                            "path": str(root),
                            "rel": "",
                            "root": str(root),
                            "reason": "workspace_missing",
                            "detail": f"原工作区目录不存在，无法核对并恢复文件：{root}",
                        })
                        continue

                    to_delete_keys = {
                        _rel_key(str(e["rel"]))
                        for e in entries
                        if not e.get("existedBeforeRollback")
                    }
                    ws_ops: list[dict[str, Any]] = []
                    for entry in entries:
                        rel = str(entry["rel"])
                        disp = _display_rel(root, rel, multi_ws)
                        target = _safe_target_path(root, rel)
                        if target is None:
                            file_conflicts.append({
                                "path": disp,
                                "rel": rel,
                                "root": str(root),
                                "reason": "unsafe_path",
                                "detail": f"路径不安全或包含符号链接，无法恢复：{disp}",
                            })
                            continue

                        cur_state = _capture_path_state(target)
                        case_from = entry.get("caseFrom")
                        if case_from:
                            try:
                                names = os.listdir(io_path(target.parent))
                            except OSError:
                                names = []
                            if Path(case_from).name in names and (is_interrupted or progress):
                                clean_paths.append(disp)
                                continue
                            if Path(rel).name not in names:
                                file_conflicts.append({
                                    "path": disp, "rel": rel, "root": str(root), "reason": "name_changed",
                                    "detail": f"撤回后文件名已被修改，已保留当前文件：{disp}",
                                })
                                continue
                        if not case_from and (is_interrupted or progress) and _entry_matches_pre_rollback_state(entry, cur_state):
                            # 中断前尚未变更该文件：当前磁盘已处于撤销目标态，无需重复删写
                            clean_paths.append(disp)
                            ws_ops.append({
                                "entry": entry,
                                "rel": rel,
                                "disp": disp,
                                "alreadyInUndoState": True,
                                "expectedPost": None,
                            })
                            continue

                        # 备份可用性检查（针对回滚前已存在、需恢复内容的文件）
                        if entry.get("existedBeforeRollback"):
                            ok_bk, bk_reason = _validate_backup_entry(run_dir, entry)
                            if not ok_bk:
                                legacy_skipped = bool(entry.get("afterSkipped"))
                                detail = (
                                    f"旧版撤回清单未保存该文件备份，无法找回：{disp}"
                                    if legacy_skipped
                                    else f"缺少或无法读取文件备份数据（{bk_reason}），无法恢复：{disp}"
                                )
                                missing_backups.append({
                                    "path": disp,
                                    "rel": rel,
                                    "root": str(root),
                                    "reason": bk_reason,
                                    "legacySkipped": legacy_skipped,
                                    "detail": detail,
                                })
                                continue

                        expected_post = entry.get("expectedPostRewindState") or entry.get("postRewindState")
                        if not isinstance(expected_post, dict):
                            expected_post = _reconstruct_legacy_post_rewind_state(root, entry, entries, checkpoint)

                        if not isinstance(expected_post, dict):
                            file_conflicts.append({
                                "path": disp,
                                "rel": rel,
                                "root": str(root),
                                "reason": "legacy_state_unverifiable",
                                "detail": f"旧版撤回清单缺少撤回后状态且无可用检查点依据，已保留当前文件：{disp}",
                            })
                            continue

                        git_exec_only = bool(expected_post.get("gitExecOnly") or entry.get("gitExecOnly"))
                        matched, mismatch_reason = _path_state_matches(
                            cur_state,
                            expected_post,
                            git_exec_only=git_exec_only,
                        )
                        if not matched:
                            file_conflicts.append({
                                "path": disp,
                                "rel": rel,
                                "root": str(root),
                                "reason": mismatch_reason,
                                "detail": f"文件在撤回后被修改或重建，已保留你的当前改动：{disp}",
                            })
                            continue

                        if entry.get("existedBeforeRollback") and cur_state.get("kind") == "dir":
                            extra_files = _dir_has_unexpected_files(root, target, to_delete_keys)
                            if extra_files:
                                file_conflicts.append({
                                    "path": disp,
                                    "rel": rel,
                                    "root": str(root),
                                    "reason": "dir_has_new_files",
                                    "detail": f"目录中存在撤回后新增的文件（{extra_files[0]}），已保留当前目录：{disp}",
                                })
                                continue

                        clean_paths.append(disp)
                        ws_ops.append({
                            "entry": entry,
                            "rel": rel,
                            "disp": disp,
                            "alreadyInUndoState": False,
                            "expectedPost": expected_post,
                            "gitExecOnly": git_exec_only,
                        })

                    checked_workspaces.append({"root": root, "ops": ws_ops})

                if missing_backups:
                    names = "、".join(m["path"] for m in missing_backups[:5])
                    more = f" 等 {len(missing_backups)} 个文件" if len(missing_backups) > 5 else ""
                    all_legacy = all(m.get("legacySkipped") for m in missing_backups)
                    err_msg = (
                        f"旧版撤回未保存 {names}{more} 的备份数据，无法恢复原文件；已保留当前文件与会话记录，未做破坏性修改。"
                        if all_legacy
                        else f"缺少或无法读取 {names}{more} 的备份数据，未执行撤销撤回；已保留当前文件、会话记录与恢复清单，请修复备份后重试。"
                    )
                    return 409, {
                        "ok": False,
                        "code": "rewind_undo_backup_missing",
                        "error": err_msg,
                        "missingBackups": missing_backups,
                        "conflicts": file_conflicts,
                        "conflictPaths": [m["path"] for m in missing_backups] + [c["path"] for c in file_conflicts],
                        "cleanPaths": clean_paths,
                        "legacyMissingBackup": all_legacy,
                        "rewindId": rewind_id,
                        "retryable": not all_legacy,
                    }

                if file_conflicts:
                    names = "、".join(c["path"] for c in file_conflicts[:5])
                    more = f" 等 {len(file_conflicts)} 个文件" if len(file_conflicts) > 5 else ""
                    err_msg = (
                        f"检测到撤回后文件已被手动修改或重建（{names}{more}），"
                        "已保留你的当前文件和会话状态，未执行撤销撤回。请先核对或移出这些修改后再重试。"
                    )
                    return 409, {
                        "ok": False,
                        "code": "rewind_undo_file_conflict",
                        "error": err_msg,
                        "conflicts": file_conflicts,
                        "conflictPaths": [c["path"] for c in file_conflicts],
                        "cleanPaths": clean_paths,
                        "rewindId": rewind_id,
                        "retryable": True,
                    }

                if not progress:
                    progress = _restore_undo_conversation(cid, run_dir, manifest, backups, cur_generation)
                    if ws_changes:
                        progress["pending"] = ws_changes
                        manifest["undoProgress"] = progress
                        atomic_json(manifest_path, manifest)
                restored_generation = progress["postRewindGeneration"]

                # 3. 两阶段按块流式从 after-blobs 恢复此前被回滚/删除的磁盘文件（落盘前再次核对版本）
                restored_files: list[str] = []
                warnings: list[str] = []
                mid_conflicts: list[dict[str, Any]] = []

                for ws_checked in checked_workspaces:
                    root = ws_checked["root"]
                    ops = [op for op in ws_checked["ops"] if not op.get("alreadyInUndoState")]
                    to_delete = sorted(
                        (op for op in ops if not op["entry"].get("existedBeforeRollback")),
                        key=lambda op: (-len(Path(op["rel"]).parts), -len(op["rel"]), op["rel"]),
                    )
                    to_write = sorted(
                        (op for op in ops if op["entry"].get("existedBeforeRollback")),
                        key=lambda op: (len(Path(op["rel"]).parts), op["rel"]),
                    )
                    deleted_in_undo: set[str] = set()
                    failed_deletes_in_undo: set[str] = set()

                    for op in to_delete:
                        rel = op["rel"]
                        disp = op["disp"]
                        target = _safe_target_path(root, rel)
                        if target is None:
                            msg = f"路径不安全，已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "unsafe_path", "detail": msg})
                            failed_deletes_in_undo.add(rel)
                            continue
                        exp_post = op.get("expectedPost")
                        if isinstance(exp_post, dict):
                            cur_now = _capture_path_state(target)
                            ok_now, mm = _path_state_matches(cur_now, exp_post, git_exec_only=bool(op.get("gitExecOnly")))
                            if not ok_now:
                                msg = f"恢复中途检测到文件已被修改（{mm}），已保留当前文件：{disp}"
                                warnings.append(msg)
                                mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": f"changed_mid_undo:{mm}", "detail": msg})
                                failed_deletes_in_undo.add(rel)
                                continue
                        io_t = io_path(target)
                        if io_t.is_file():
                            try:
                                io_t.unlink()
                                _prune_empty_parents(target, root)
                                restored_files.append(disp)
                                deleted_in_undo.add(rel)
                            except OSError as exc:
                                msg = f"还原删除状态失败 {disp}：{exc}"
                                warnings.append(msg)
                                mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "delete_failed", "detail": msg})
                                failed_deletes_in_undo.add(rel)

                    for op in to_write:
                        entry = op["entry"]
                        rel = op["rel"]
                        disp = op["disp"]
                        blocker = next((f for f in failed_deletes_in_undo if _paths_conflict_hierarchy(rel, f)), None)
                        if blocker is not None:
                            msg = f"前置路径未清理（{_display_rel(root, blocker, multi_ws)}），已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "blocked_by_conflict", "detail": msg})
                            continue
                        target = _safe_target_path(root, rel)
                        if target is None:
                            msg = f"路径不安全，已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "unsafe_path", "detail": msg})
                            continue
                        exp_post = op.get("expectedPost")
                        if isinstance(exp_post, dict):
                            cur_now = _capture_path_state(target)
                            phase1_cleared = (
                                any(_is_ancestor_rel(d, rel) for d in deleted_in_undo)
                                or any(_is_ancestor_rel(rel, d) for d in deleted_in_undo)
                            )
                            if not phase1_cleared:
                                ok_now, mm = _path_state_matches(cur_now, exp_post, git_exec_only=bool(op.get("gitExecOnly")))
                                if not ok_now:
                                    msg = f"恢复中途检测到文件已被修改（{mm}），已保留当前文件：{disp}"
                                    warnings.append(msg)
                                    mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": f"changed_mid_undo:{mm}", "detail": msg})
                                    continue
                        io_t = io_path(target)
                        try:
                            is_dir_now = io_t.is_dir()
                        except NotADirectoryError:
                            is_dir_now = False
                        if is_dir_now and not _is_link_or_junction(target):
                            try:
                                io_t.rmdir()
                            except OSError as exc:
                                msg = f"同名目录非空，无法恢复文件 {disp}：{exc}"
                                warnings.append(msg)
                                mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "dir_not_empty", "detail": msg})
                                continue
                        try:
                            case_from = entry.get("caseFrom")
                            if case_from:
                                target = _case_destination(root, rel, case_from)
                            if case_from and _case_rename_only(entry):
                                os.rename(io_path(root / rel), io_path(target))
                            else:
                                _atomic_write_from_blob(
                                    run_dir,
                                    str(entry.get("afterBlob") or ""),
                                    target,
                                    mode=entry.get("afterMode"),
                                    expected_size=entry.get("afterSize"),
                                )
                            restored_files.append(disp)
                        except OSError as exc:
                            msg = f"恢复文件失败 {disp}：{exc}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "write_failed", "detail": msg})

                    try:
                        W._invalidate_git_changes_cache({"path": str(root)})
                    except Exception:
                        pass

                # 4. 仅在撤销真正完成后恢复 change_history 活动归属与持久日志，绝不在冲突或失败时提前切换
                undone_now = time.time()
                failed_undo_paths = [
                    {"root": str(mc.get("root") or ""), "rel": str(mc.get("rel") or "")}
                    for mc in mid_conflicts
                    if mc.get("root") and mc.get("rel")
                ]
                try:
                    from . import change_history as _CH_UNDO

                    undone_effect = _CH_UNDO.mark_rewind_undone(
                        cid,
                        rewind_id,
                        failed_paths=failed_undo_paths,
                        undone_at=undone_now,
                    )
                    _mark_rewind_journal_undone(
                        run_dir,
                        rewind_id,
                        undone_at=undone_now,
                        partial=bool(mid_conflicts),
                        conflicts=mid_conflicts,
                        remaining_applied_paths=(
                            undone_effect.get("remainingAppliedPaths")
                            if isinstance(undone_effect, dict)
                            else None
                        ),
                    )
                except Exception:
                    pass

                if checkpoint is not None and not mid_conflicts and manifest.get("restoreFiles", True):
                    git_ws = [
                        ws for ws in (checkpoint.get("workspaces") or ())
                        if isinstance(ws, dict) and ws.get("mode") == "git" and ws.get("root")
                    ]
                    if git_ws:
                        _refresh_thread_diff_summary(cid, git_ws)

                # 5. 同步刷新 会话记录.md
                _sync_conversation_record_safe(run_dir)

                # Retry only failed paths. Never replay an already restored
                # conversation or touch files successfully restored in an earlier pass.
                if mid_conflicts:
                    failed = {(mc["root"], mc["rel"]) for mc in mid_conflicts}
                    pending = []
                    for ws in ws_changes:
                        entries = [e for e in ws["entries"] if (ws["root"], e["rel"]) in failed]
                        if entries:
                            pending.append({"root": ws["root"], "entries": entries})
                    progress["pending"] = pending
                    manifest["undoPartial"] = True
                    manifest["undoConflicts"] = mid_conflicts
                else:
                    manifest["undone"] = True
                    manifest["undoneAt"] = undone_now
                    manifest.pop("undoProgress", None)
                    manifest.pop("undoPartial", None)
                    manifest.pop("undoConflicts", None)
                atomic_json(manifest_path, manifest)

                resp: dict[str, Any] = {
                    "ok": True,
                    "rewindId": rewind_id,
                    "generation": restored_generation,
                    "restoredFiles": restored_files,
                    "warnings": warnings,
                }
                if mid_conflicts:
                    resp["partial"] = True
                    resp["retryable"] = True
                    resp["conflicts"] = mid_conflicts
                return 200, resp
