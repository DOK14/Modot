"""Path safety, ignore rules, atomic writes, content-addressed blob store, rewind journal, and Git plumbing."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any

from . import _tr

def _path_dedup_key(path: Path | str) -> str:
    raw = str(path)
    return raw.casefold() if _tr()._CASE_INSENSITIVE_PATHS else raw


def _rel_key(rel: str) -> str:
    norm = _tr()._normalize_rel(rel)
    return norm.casefold() if _tr()._CASE_INSENSITIVE_PATHS else norm


def _default_posix_mode() -> int:
    with _tr()._UMASK_LOCK:
        u = os.umask(0o022)
        os.umask(u)
    return 0o666 & ~u


def _posix_mode_matches(target: Path, expected_mode: int | None, *, git_exec_only: bool = False) -> bool:
    if _tr()._IS_WINDOWS or expected_mode is None:
        return True
    try:
        cur_mode = _tr().io_path(target).stat().st_mode & 0o777
    except OSError:
        return False
    if git_exec_only:
        return bool(cur_mode & 0o111) == bool(expected_mode & 0o111)
    return cur_mode == (int(expected_mode) & 0o777)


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
    jpath = _tr()._rewind_history_path(run_dir)
    rewinds: list[dict[str, Any]] = []
    if _tr().io_path(jpath).is_file():
        try:
            parsed = json.loads(_tr().read_text(jpath))
            if isinstance(parsed, dict) and isinstance(parsed.get("rewinds"), list):
                rewinds = [r for r in parsed["rewinds"] if isinstance(r, dict)]
        except Exception:
            rewinds = []
    rid = str(entry.get("rewindId") or "")
    rewinds = [r for r in rewinds if str(r.get("rewindId") or "") != rid]
    rewinds.append(entry)
    _tr().atomic_json(jpath, {"version": 1, "rewinds": rewinds})


def _mark_rewind_journal_undone(
    run_dir: Path,
    rewind_id: str,
    *,
    undone_at: float,
    partial: bool = False,
    conflicts: list[dict[str, Any]] | None = None,
    remaining_applied_paths: list[dict[str, Any]] | None = None,
) -> None:
    jpath = _tr()._rewind_history_path(run_dir)
    if not _tr().io_path(jpath).is_file():
        return
    try:
        parsed = json.loads(_tr().read_text(jpath))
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
        _tr().atomic_json(jpath, {"version": 1, "rewinds": rewinds})


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    target = _tr().io_path(path)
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
        if not _tr()._IS_WINDOWS:
            effective_mode = (int(mode) & 0o777) if mode is not None else _tr()._default_posix_mode()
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
                    not _tr()._IS_WINDOWS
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
        _tr()._atomic_write_bytes(events_path, data)
        return
    except PermissionError as err:
        transient_win = (
            _tr()._IS_WINDOWS
            and (getattr(err, "winerror", None) in (5, 32, 33) or err.errno == 13)
        )
        if not transient_win or not _tr().io_path(events_path).is_file():
            raise
    target = _tr().io_path(events_path)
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
    digest = _tr()._sha256_bytes(data)
    bdir = _tr()._blobs_dir(run_dir)
    dest = bdir / digest
    if _tr().io_path(dest).is_file():
        return digest, 0
    _tr()._atomic_write_bytes(dest, data)
    return digest, len(data)


def _sha256_file_stream(path: Path) -> tuple[str, int]:
    """按块流式计算文件 SHA-256 与字节长度，避免将大文件整块读入内存。"""
    hasher = hashlib.sha256()
    total = 0
    with _tr().io_path(path).open("rb") as stream:
        while True:
            chunk = stream.read(_tr().STREAM_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total


def _store_blob_from_file(run_dir: Path, src: Path) -> tuple[str, int, int]:
    """按块流式将文件写入 `<run_dir>/rewind-blobs/<sha256>`，返回 `(sha256, size, newly_written_bytes)`。"""
    bdir = _tr()._blobs_dir(run_dir)
    io_bdir = _tr().io_path(bdir)
    io_bdir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rwblob-", suffix=".tmp", dir=io_bdir)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out_stream, _tr().io_path(src).open("rb") as in_stream:
            while True:
                chunk = in_stream.read(_tr().STREAM_CHUNK_BYTES)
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
        io_dest = _tr().io_path(dest_path)
        if io_dest.is_file() and not _tr()._is_link_or_junction(dest_path):
            ok_existing, _ = _tr()._verify_blob_readable(run_dir, digest, expected_size=total)
            if ok_existing:
                return digest, total, 0
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp_name, io_dest)
                break
            except PermissionError as err:
                if (
                    not _tr()._IS_WINDOWS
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
    blob_path = _tr()._blobs_dir(run_dir) / str(digest)
    if _tr()._is_link_or_junction(blob_path):
        return False, "blob_is_symlink"
    io_p = _tr().io_path(blob_path)
    if not io_p.is_file():
        return False, "blob_missing"
    try:
        actual_digest, actual_size = _tr()._sha256_file_stream(blob_path)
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
    blob_path = _tr()._blobs_dir(run_dir) / str(digest)
    if _tr()._is_link_or_junction(blob_path) or not _tr().io_path(blob_path).is_file():
        raise FileNotFoundError(f"缺少备份文件数据：{digest}")
    io_target = _tr().io_path(target)
    io_target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".rw-", suffix=".tmp", dir=io_target.parent)
    hasher = hashlib.sha256()
    total = 0
    try:
        with os.fdopen(fd, "wb") as out_stream, _tr().io_path(blob_path).open("rb") as in_stream:
            while True:
                chunk = in_stream.read(_tr().STREAM_CHUNK_BYTES)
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
        if not _tr()._IS_WINDOWS:
            effective_mode = (int(mode) & 0o777) if mode is not None else _tr()._default_posix_mode()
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
                    not _tr()._IS_WINDOWS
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
    if _tr()._is_link_or_junction(target):
        return {"exists": True, "kind": "symlink", "sha256": None, "size": 0, "mode": None}
    io_t = _tr().io_path(target)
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
            digest, size = _tr()._sha256_file_stream(target)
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
        if not _tr()._IS_WINDOWS:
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
    p = _tr().io_path(_tr()._blobs_dir(run_dir) / digest)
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
    norm = _tr()._normalize_rel(rel).lower()
    if norm not in _tr()._EPHEMERAL_MCP_PATHS:
        return False
    if norm == ".agents/mcp_config.json":
        return True
    if isinstance(raw, bytes) and (
        (b"MODOT_MCP_TOKEN" in raw and (b"loop.modot_mcp_server" in raw or b"mcp-server" in raw))
        or b'"_modotEphemeral"' in raw
    ):
        return True
    try:
        from ..engines.workspace_diff import _is_modot_ephemeral_agy_mcp

        if _is_modot_ephemeral_agy_mcp(root, norm, a_raw=raw):
            return True
    except Exception:
        pass
    try:
        p = _tr().io_path(root / norm)
        if p.is_file() and p.stat().st_size <= 64 * 1024:
            txt = p.read_text(encoding="utf-8", errors="replace")
            if ("MODOT_MCP_TOKEN" in txt and ("loop.modot_mcp_server" in txt or "mcp-server" in txt)) or '"_modotEphemeral"' in txt:
                return True
    except OSError:
        pass
    return False


def _should_ignore_rel(root: Path, rel: str, *, is_git: bool, raw: bytes | None = None) -> bool:
    norm = _tr()._normalize_rel(rel)
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return True
    ignore_dirs = _tr()._GIT_IGNORE_DIRS if is_git else _tr()._FS_IGNORE_DIRS
    if any(p in ignore_dirs for p in parts[:-1]):
        return True
    if parts[0] in ignore_dirs:
        return True
    if len(parts) == 1 and (_tr()._RECORD_FILE_RE.match(parts[0]) or _tr()._TEMP_RECORD_RE.match(parts[0])):
        return True
    if _tr()._is_ephemeral_mcp_file(root, norm, raw=raw):
        return True
    return False


def _is_link_or_junction(path: Path) -> bool:
    """检测符号链接与 Windows NTFS 目录联接（Junction），防止穿越工作区边界。"""
    p = _tr().io_path(path)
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
    root_resolved = _tr().resolve_path(root)
    candidate = root_resolved / rel_path
    # 逐级检查已存在的父目录和目标，拒绝任意符号链接与 NTFS 目录联接；
    # 若父路径段被普通文件占位（目录→文件同名替换），停止向下 lstat，由两阶段回滚先删占位文件。
    cur = root_resolved
    blocked_by_file = False
    parts = rel_path.parts
    for idx, part in enumerate(parts):
        cur = cur / part
        if _tr()._is_link_or_junction(cur):
            return None
        if idx < len(parts) - 1:
            try:
                if _tr().io_path(cur).is_file():
                    blocked_by_file = True
                    break
            except OSError:
                pass
    try:
        resolved = _tr().resolve_path(candidate)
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
    root_resolved = _tr().resolve_path(stop_root)
    cur = path.parent
    while cur != root_resolved and cur.is_relative_to(root_resolved):
        if _tr()._is_link_or_junction(cur):
            break
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def _git_run(root: Path, *args: str, timeout: float = 15.0) -> tuple[int, bytes, bytes]:
    exe = _tr().W.git_exe()
    if not exe:
        return -1, b"", b"git unavailable"
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.run(
            [exe, "--no-optional-locks", "-c", "core.longpaths=true", "-c", "core.quotepath=false", "-C", str(root), *args],
            capture_output=True,
            timeout=timeout,
            env=env,
            creationflags=_tr()._CREATE_NO_WINDOW,
        )
        return proc.returncode, proc.stdout or b"", proc.stderr or b""
    except Exception as exc:
        return -1, b"", str(exc).encode("utf-8", errors="replace")


def _is_git_repo_root(root: Path) -> bool:
    if not (_tr().io_path(root / ".git").exists()):
        return False
    if not _tr().W.git_exe():
        return False
    rc, out, _ = _tr()._git_run(root, "rev-parse", "--is-inside-work-tree")
    return rc == 0 and out.decode("utf-8", errors="replace").strip().lower() == "true"


def _git_current_branch(root: Path) -> str:
    """返回当前分支短名；分离头状态返回 `"HEAD"`。"""
    rc, out, _ = _tr()._git_run(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc == 0:
        name = out.decode("utf-8", errors="replace").strip()
        if name:
            return name
    return "HEAD"


def _git_ls_tree_entry(root: Path, rev: str, rel: str) -> tuple[str, str] | None:
    """用 `git ls-tree -z <rev> -- <rel>` 精确核对条目 mode 与对象类型（blob/tree/commit）。"""
    if not rev:
        return None
    norm_rel = _tr()._normalize_rel(rel).rstrip("/")
    if not norm_rel:
        return None
    rc, out, _ = _tr()._git_run(root, "ls-tree", "-z", rev, "--", norm_rel)
    if rc != 0 or not out:
        return None
    for rec in out.split(b"\0"):
        if not rec or b"\t" not in rec:
            continue
        header_b, path_b = rec.split(b"\t", 1)
        entry_path = _tr()._normalize_rel(path_b.decode("utf-8", errors="replace")).rstrip("/")
        if entry_path != norm_rel:
            continue
        parts = header_b.decode("ascii", errors="replace").split()
        if len(parts) >= 2:
            return parts[0], parts[1]
    return None


def _git_read_blob_worktree_bytes(root: Path, rev: str, rel: str) -> bytes | None:
    """以工作树过滤器（保留 Windows core.autocrlf CRLF）只读导出 blob，失败时回退 `git show`。"""
    rc, out, _ = _tr()._git_run(root, "cat-file", "--filters", f"{rev}:{rel}")
    if rc == 0:
        return out
    rc2, out2, _ = _tr()._git_run(root, "show", f"{rev}:{rel}")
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
