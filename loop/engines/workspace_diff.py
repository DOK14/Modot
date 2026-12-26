#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 CLI 工作区文件快照、Git Worktree 差异采集与进程树安全终止。"""
from __future__ import annotations

from collections.abc import Iterable
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
from typing import Any

from .. import workbench as W
from .common import IS_WINDOWS, _CREATE_NO_WINDOW

_WS_SNAP_IGNORE_DIRS = {
    ".git", ".agents", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", "target", ".next", ".nuxt", ".cache", ".pytest_cache",
}
_WS_SNAP_RECORD_RE = re.compile(r"^会话记录(?: \((?:[2-9]|[1-9][0-9]+)\))?\.md$")
_WS_SNAP_MAX_FILES = 4000
_WS_SNAP_MAX_FILE_BYTES = 4 * 1024 * 1024
_IMPORTED_MTIME_GRACE_SEC = 2.0


def _should_ignore_snapshot_rel(rel: str) -> bool:
    norm = str(rel or "").replace("\\", "/").lstrip("./")
    if not norm:
        return True
    parts = norm.split("/")
    if any(p in _WS_SNAP_IGNORE_DIRS for p in parts[:-1]):
        return True
    if parts[0] in _WS_SNAP_IGNORE_DIRS:
        return True
    if len(parts) == 1 and _WS_SNAP_RECORD_RE.match(parts[0]):
        return True
    return False


def _read_bounded_file_with_mtime(path: Path) -> tuple[bytes | dict[str, Any] | None, float | None]:
    try:
        if path.is_symlink():
            try:
                mtime_l: float | None = float(path.lstat().st_mtime)
            except OSError:
                mtime_l = None
            return {"kind": "symlink", "hash": None}, mtime_l
        st = path.stat()
        if not os.path.isfile(path):
            return None, None
        mtime = float(st.st_mtime)
        if st.st_size > _WS_SNAP_MAX_FILE_BYTES:
            return {"kind": "large", "hash": None, "bytes": st.st_size}, mtime
        return path.read_bytes(), mtime
    except OSError:
        return None, None


def _read_bounded_file(path: Path) -> bytes | dict[str, Any] | None:
    return _read_bounded_file_with_mtime(path)[0]


def _normalize_rel_path(cwd: Path, raw_path: Any) -> str:
    s = str(raw_path or "").strip().strip('"').strip("'")
    if not s:
        return ""
    norm_s = s.replace("\\", "/")
    try:
        p = Path(s)
        if p.is_absolute():
            root_resolved = cwd.resolve()
            try:
                rel = p.resolve().relative_to(root_resolved).as_posix()
            except (ValueError, OSError):
                try:
                    rel = p.relative_to(cwd).as_posix()
                except ValueError:
                    return ""
            norm_s = rel
    except OSError:
        return ""
    while norm_s.startswith("./"):
        norm_s = norm_s[2:]
    norm_s = norm_s.lstrip("/")
    if not norm_s or norm_s == "." or norm_s.startswith("../") or "/../" in norm_s:
        return ""
    return norm_s


def _path_lookup_key(rel: str) -> str:
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    return norm.casefold() if IS_WINDOWS else norm


def _build_path_lookup(cwd: Path, paths: Iterable[str] | None) -> set[str]:
    out: set[str] = set()
    if not paths:
        return out
    for raw in paths:
        norm = _normalize_rel_path(cwd, raw)
        if norm:
            out.add(_path_lookup_key(norm))
    return out


def _resolve_after_mtime(root: Path, rel: str, a_entry: dict[str, Any] | None) -> float | None:
    if isinstance(a_entry, dict) and isinstance(a_entry.get("mtime"), (int, float)):
        return float(a_entry["mtime"])
    try:
        fp = root / rel
        st = fp.lstat() if fp.is_symlink() else fp.stat()
        return float(st.st_mtime)
    except OSError:
        return None


def _count_text_lines(raw: bytes | dict[str, Any] | None) -> int:
    if not isinstance(raw, bytes) or b"\0" in raw:
        return 0
    try:
        txt = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return 0
    return len(txt.splitlines())


def _is_imported_new_file(
    root: Path,
    rel: str,
    a_entry: dict[str, Any] | None,
    *,
    cutoff_ts: float | None,
    written_lookup: set[str],
) -> bool:
    if _path_lookup_key(rel) in written_lookup:
        return False
    if cutoff_ts is None:
        return False
    after_mtime = _resolve_after_mtime(root, rel, a_entry)
    if after_mtime is None:
        return False
    return after_mtime < (cutoff_ts - _IMPORTED_MTIME_GRACE_SEC)


def _git_run_bytes(git_bin: str, root: Path, *args: str, timeout: float = 8.0) -> tuple[int, bytes]:
    try:
        r = subprocess.run(
            [git_bin, "-C", str(root), *args],
            capture_output=True, timeout=timeout, creationflags=_CREATE_NO_WINDOW,
        )
        return r.returncode, r.stdout or b""
    except Exception:
        return -1, b""


def snapshot_workspace_files(cwd: str | Path) -> dict[str, Any]:
    """采集单轮 CLI 运行前/后的工作目录轻量快照（Git 仓库走快速状态索引，普通会话目录走有界遍历）。"""
    root = Path(cwd)
    if not root.is_dir():
        return {"mode": "none", "root": str(root), "capturedAt": time.time(), "files": {}}

    git_bin = os.environ.get("HARNESS_GIT") or shutil.which("git")
    if git_bin and (root / ".git").exists():
        rc_h, head_b = _git_run_bytes(git_bin, root, "rev-parse", "HEAD")
        head = head_b.decode("utf-8", errors="replace").strip() if rc_h == 0 else ""
        rc_b, br_b = _git_run_bytes(git_bin, root, "rev-parse", "--abbrev-ref", "HEAD")
        branch = br_b.decode("utf-8", errors="replace").strip() if rc_b == 0 else ""
        rc_s, st_b = _git_run_bytes(git_bin, root, "status", "--porcelain=v1", "-uall", "-z")
        if rc_s == 0:
            dirty_paths: set[str] = set()
            tokens = st_b.split(b"\0")
            i = 0
            while i < len(tokens):
                entry = tokens[i]
                i += 1
                if len(entry) < 4:
                    continue
                code = entry[:2].decode("ascii", errors="replace")
                rel = entry[3:].decode("utf-8", errors="replace").replace("\\", "/")
                if not _should_ignore_snapshot_rel(rel):
                    dirty_paths.add(rel)
                if code[0] in ("R", "C") and i < len(tokens):
                    old_rel = tokens[i].decode("utf-8", errors="replace").replace("\\", "/")
                    i += 1
                    if not _should_ignore_snapshot_rel(old_rel):
                        dirty_paths.add(old_rel)
            files: dict[str, dict[str, Any]] = {}
            for rel in sorted(dirty_paths):
                raw, mtime = _read_bounded_file_with_mtime(root / rel)
                if raw is None:
                    files[rel] = {"absent": True, "bytes": None, "hash": None, "mtime": None}
                elif isinstance(raw, dict):
                    files[rel] = {"absent": False, "bytes": raw, "hash": None, "mtime": mtime}
                else:
                    files[rel] = {
                        "absent": False,
                        "bytes": raw,
                        "hash": hashlib.sha256(raw).hexdigest(),
                        "mtime": mtime,
                    }
            return {
                "mode": "git",
                "root": str(root),
                "capturedAt": time.time(),
                "gitBin": git_bin,
                "head": head,
                "branch": branch,
                "files": files,
            }

    # 普通非 Git 会话工作目录：有界扫描（忽略依赖目录、.agents 与 Modot 自动同步的 会话记录.md）
    files = {}
    count = 0
    for base, dirs, names in os.walk(str(root), followlinks=False):
        dirs[:] = [
            d for d in dirs
            if d not in _WS_SNAP_IGNORE_DIRS and not (Path(base) / d).is_symlink()
        ]
        for name in names:
            rel = (Path(base) / name).relative_to(root).as_posix()
            if _should_ignore_snapshot_rel(rel):
                continue
            count += 1
            if count > _WS_SNAP_MAX_FILES:
                break
            raw, mtime = _read_bounded_file_with_mtime(Path(base) / name)
            if raw is None:
                continue
            if isinstance(raw, dict):
                files[rel] = {"absent": False, "bytes": raw, "hash": None, "mtime": mtime}
            else:
                files[rel] = {
                    "absent": False,
                    "bytes": raw,
                    "hash": hashlib.sha256(raw).hexdigest(),
                    "mtime": mtime,
                }
        if count > _WS_SNAP_MAX_FILES:
            break
    return {
        "mode": "fs",
        "root": str(root),
        "capturedAt": time.time(),
        "head": "",
        "branch": "",
        "files": files,
    }


def _line_diff_stats(before_bytes: bytes | dict[str, Any] | None, after_bytes: bytes | dict[str, Any] | None, rel: str) -> tuple[int, int, str]:
    if isinstance(before_bytes, dict) or isinstance(after_bytes, dict):
        return 0, 0, ""
    if (isinstance(before_bytes, bytes) and b"\0" in before_bytes) or (isinstance(after_bytes, bytes) and b"\0" in after_bytes):
        return 0, 0, ""
    try:
        a_txt = before_bytes.decode("utf-8-sig").replace("\r\n", "\n") if isinstance(before_bytes, bytes) else ""
        b_txt = after_bytes.decode("utf-8-sig").replace("\r\n", "\n") if isinstance(after_bytes, bytes) else ""
    except UnicodeDecodeError:
        return 0, 0, ""
    al = a_txt.splitlines(keepends=True)
    bl = b_txt.splitlines(keepends=True)
    added = removed = 0
    if len(al) + len(bl) <= 50000:
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, al, bl).get_opcodes():
            if tag != "equal":
                removed += i2 - i1
                added += j2 - j1
    patch = "".join(difflib.unified_diff(
        al, bl,
        fromfile=("a/" + rel) if before_bytes is not None else "/dev/null",
        tofile=("b/" + rel) if after_bytes is not None else "/dev/null",
        n=2,
    ))
    return added, removed, patch


def diff_workspace_snapshots(
    before: dict[str, Any],
    after: dict[str, Any],
    cwd: str | Path,
    *,
    max_patch_chars: int = 8000,
    turn_started_at: float | None = None,
    written_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """比较 CLI 运行前/后快照，生成精确单轮文件变更明细（同时支持 Git 仓库与普通会话目录）。"""
    root = Path(cwd)
    mode = after.get("mode") or before.get("mode") or "none"
    raw_cutoff = turn_started_at if turn_started_at is not None else before.get("capturedAt")
    cutoff_ts = float(raw_cutoff) if isinstance(raw_cutoff, (int, float)) else None
    written_lookup = _build_path_lookup(root, written_paths)

    genuine_changes: list[dict[str, Any]] = []
    genuine_summary_files: list[dict[str, Any]] = []
    imported_changes: list[dict[str, Any]] = []
    imported_summary_files: list[dict[str, Any]] = []
    patches: list[str] = []
    added_total = 0
    deleted_total = 0

    def _record_entry(
        rel: str,
        b_raw: bytes | dict[str, Any] | None,
        a_raw: bytes | dict[str, Any] | None,
        a_entry: dict[str, Any] | None,
    ) -> None:
        nonlocal added_total, deleted_total
        if b_raw is None and a_raw is not None and _is_imported_new_file(
            root,
            rel,
            a_entry,
            cutoff_ts=cutoff_ts,
            written_lookup=written_lookup,
        ):
            imported_lines = _count_text_lines(a_raw)
            imported_changes.append({
                "path": rel,
                "status": "imported",
                "attribution": "imported_existing_file",
                "imported": True,
                "added": 0,
                "deleted": 0,
                "importedLines": imported_lines,
                "beforeBytes": b_raw,
                "afterBytes": a_raw,
            })
            imported_summary_files.append({
                "path": rel,
                "status": "imported",
                "attribution": "imported_existing_file",
                "imported": True,
                "added": 0,
                "deleted": 0,
            })
            return
        status = "added" if b_raw is None else ("deleted" if a_raw is None else "modified")
        add_n, del_n, p_txt = _line_diff_stats(b_raw, a_raw, rel)
        added_total += add_n
        deleted_total += del_n
        if p_txt:
            patches.append(p_txt)
        genuine_changes.append({
            "path": rel,
            "status": status,
            "added": add_n,
            "deleted": del_n,
            "beforeBytes": b_raw,
            "afterBytes": a_raw,
        })
        genuine_summary_files.append({"path": rel, "status": status, "added": add_n, "deleted": del_n})

    if mode == "git" and before.get("mode") == "git":
        git_bin = after.get("gitBin") or before.get("gitBin") or os.environ.get("HARNESS_GIT") or shutil.which("git") or ""
        head_before = str(before.get("head") or "")
        head_after = str(after.get("head") or "")
        before_map = before.get("files") or {}
        after_map = after.get("files") or {}
        candidates = set(before_map.keys()) | set(after_map.keys())
        if git_bin and head_before and head_after and head_before != head_after:
            rc_d, out_d = _git_run_bytes(git_bin, root, "diff", "--name-only", "-z", head_before, head_after)
            if rc_d == 0:
                for p in out_d.decode("utf-8", errors="replace").split("\0"):
                    rel = p.replace("\\", "/").strip()
                    if rel and not _should_ignore_snapshot_rel(rel):
                        candidates.add(rel)

        def _git_blob(rev: str, rel: str) -> bytes | None:
            if not git_bin or not rev:
                return None
            rc_c, raw_c = _git_run_bytes(git_bin, root, "show", f"{rev}:{rel}")
            return raw_c if rc_c == 0 else None

        for rel in sorted(candidates):
            b_entry = before_map.get(rel)
            a_entry = after_map.get(rel)
            b_raw = b_entry["bytes"] if b_entry is not None else _git_blob(head_before, rel)
            if a_entry is not None:
                a_raw = a_entry["bytes"]
                eff_a_entry = a_entry
            else:
                a_raw, a_mtime = _read_bounded_file_with_mtime(root / rel)
                eff_a_entry = {"mtime": a_mtime} if a_mtime is not None else None
            if _is_modot_ephemeral_agy_mcp(root, rel, b_raw=b_raw, a_raw=a_raw):
                continue
            if b_raw == a_raw:
                continue
            _record_entry(rel, b_raw, a_raw, eff_a_entry)
    elif mode == "fs":
        before_map = before.get("files") or {}
        after_map = after.get("files") or {}
        for rel in sorted(set(before_map.keys()) | set(after_map.keys())):
            b_entry = before_map.get(rel)
            a_entry = after_map.get(rel)
            if b_entry and a_entry and b_entry.get("hash") is not None and b_entry.get("hash") == a_entry.get("hash"):
                continue
            b_raw = b_entry["bytes"] if b_entry else None
            a_raw = a_entry["bytes"] if a_entry else None
            if _is_modot_ephemeral_agy_mcp(root, rel, b_raw=b_raw, a_raw=a_raw):
                continue
            if b_raw == a_raw:
                continue
            _record_entry(rel, b_raw, a_raw, a_entry)

    all_summary_files = genuine_summary_files + imported_summary_files
    bounded_changes = genuine_changes[:120] + imported_changes[:_WS_SNAP_MAX_FILES]
    genuine_count = len(genuine_summary_files)
    imported_count = len(imported_summary_files)
    imported_paths = [f["path"] for f in imported_summary_files]

    if added_total or deleted_total or genuine_count:
        summary_text = f"+{added_total} -{deleted_total}"
    elif imported_count:
        summary_text = f"引入 {imported_count} 个文件"
    else:
        summary_text = "无改动"

    full_patch = "".join(patches)
    stat_lines = [
        (
            f" {f['path']} | imported"
            if f["status"] == "imported"
            else f" {f['path']} | +{f['added']} -{f['deleted']} ({f['status']})"
        )
        for f in all_summary_files[:40]
    ]
    return {
        "available": True,
        "source": "git_snapshot" if mode == "git" else "workspace_snapshot",
        "branch": str(after.get("branch") or before.get("branch") or ""),
        "head": str(after.get("head") or before.get("head") or ""),
        "cwd": str(root),
        "changedCount": genuine_count,
        "filesChanged": genuine_count,
        "importedCount": imported_count,
        "importedPaths": imported_paths,
        "added": added_total,
        "deleted": deleted_total,
        "removed": deleted_total,
        "summary": summary_text,
        "files": all_summary_files[:80],
        "changes": bounded_changes,
        "statText": "\n".join(stat_lines)[:4000],
        "patch": full_patch[:max_patch_chars],
        "patchTruncated": len(full_patch) > max_patch_chars,
    }


_EPHEMERAL_MCP_PATHS = frozenset({
    ".agents/mcp_config.json",
    ".mcp.json",
    ".cursor/mcp.json",
    ".gemini/settings.json",
    ".qwen/settings.json",
    ".qoder/mcp.json",
})


def _is_modot_ephemeral_agy_mcp(
    root: Path,
    rel: str,
    *,
    b_raw: bytes | dict[str, Any] | None = None,
    a_raw: bytes | dict[str, Any] | None = None,
) -> bool:
    """识别并过滤由 Modot 托管的临时工作区 MCP/推理覆盖文件，防止污染 Git Diff 或变更卡。"""
    norm_rel = str(rel or "").replace("\\", "/").strip().lower()
    if norm_rel not in _EPHEMERAL_MCP_PATHS:
        return False
    for raw_buf in (a_raw, b_raw):
        if isinstance(raw_buf, bytes) and (
            (b"MODOT_MCP_TOKEN" in raw_buf and (b"loop.modot_mcp_server" in raw_buf or b"mcp-server" in raw_buf))
            or b'"_modotEphemeral"' in raw_buf
        ):
            return True
    if norm_rel == ".agents/mcp_config.json":
        try:
            from .. import agy_warm_pool as _awp_chk
            if _awp_chk.POOL.owns_mcp_config(root):
                return True
        except Exception:
            pass
    try:
        cfg_p = root / norm_rel
        if cfg_p.is_file() and cfg_p.stat().st_size <= 64 * 1024:
            txt = cfg_p.read_text(encoding="utf-8", errors="replace")
            if ("MODOT_MCP_TOKEN" in txt and ("loop.modot_mcp_server" in txt or "mcp-server" in txt)) or '"_modotEphemeral"' in txt:
                return True
    except OSError:
        pass
    return False


def collect_worktree_diff(
    cwd: str | Path,
    *,
    max_patch_chars: int = 8000,
    include_untracked: bool = True,
    turn_started_at: float | None = None,
    written_paths: Iterable[str] | None = None,
    imported_paths: Iterable[str] | None = None,
) -> dict[str, Any]:
    """对任意会话目录/Worktree 跑只读 Git Diff 汇总，让 AGY/Codex/WorkBuddy/API 统一复用 Modot Diff 体系。"""
    root = Path(cwd)
    if not root.is_dir():
        return {"available": False, "reason": "工作目录不存在", "files": [], "added": 0, "deleted": 0}
    git_bin = os.environ.get("HARNESS_GIT") or shutil.which("git")
    if not git_bin:
        return {"available": False, "reason": "未检测到 Git 可执行文件", "files": [], "added": 0, "deleted": 0}

    def _git(*args: str, timeout: float = 8.0) -> tuple[int, str]:
        try:
            r = subprocess.run(
                [git_bin, "-c", "core.quotepath=false", "-C", str(root), *args],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=_CREATE_NO_WINDOW,
            )
            return r.returncode, r.stdout or ""
        except Exception:
            return -1, ""

    rc, branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0:
        # 兼容尚无初始提交（unborn HEAD）的 Git 仓库
        rc_inside, inside_out = _git("rev-parse", "--is-inside-work-tree")
        if rc_inside != 0 or inside_out.strip().lower() != "true":
            return {"available": False, "reason": "当前目录不是 Git 仓库", "files": [], "added": 0, "deleted": 0}
        branch = "HEAD"

    written_lookup = _build_path_lookup(root, written_paths)
    imported_lookup = _build_path_lookup(root, imported_paths)
    cutoff_ts = float(turn_started_at) if isinstance(turn_started_at, (int, float)) else None

    _, status_out = _git("status", "--porcelain=v1", "-uall" if include_untracked else "-uno")
    raw_files: list[dict[str, Any]] = []
    for ln in status_out.splitlines():
        if len(ln) < 4:
            continue
        code = ln[:2]
        rel = ln[3:].strip()
        if " -> " in rel and (code[0] in ("R", "C") or code[1] in ("R", "C")):
            rel = rel.split(" -> ", 1)[1].strip()
        if len(rel) >= 2 and rel[0] == '"' and rel[-1] == '"':
            rel = rel[1:-1]
        rel = rel.replace("\\", "/")
        if _is_modot_ephemeral_agy_mcp(root, rel):
            continue
        if code == "??":
            raw_files.append({"path": rel, "status": "untracked", "added": 0, "deleted": 0})
        else:
            raw_files.append({"path": rel, "status": code.strip() or "M", "added": 0, "deleted": 0})

    rc_num, numstat = _git("diff", "--numstat", "HEAD")
    if rc_num != 0:
        _, numstat = _git("diff", "--cached", "--numstat")
    stats_by_path: dict[str, tuple[int, int]] = {}
    for ln in numstat.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 3:
            a = int(parts[0]) if parts[0].isdigit() else 0
            d = int(parts[1]) if parts[1].isdigit() else 0
            p_key = parts[2].strip().replace("\\", "/")
            if _is_modot_ephemeral_agy_mcp(root, p_key):
                continue
            stats_by_path[p_key] = (a, d)

    genuine_files: list[dict[str, Any]] = []
    imported_files: list[dict[str, Any]] = []
    untracked: list[str] = []
    seen_paths: set[str] = set()
    added_total = 0
    deleted_total = 0

    for f in raw_files:
        rel = f["path"]
        seen_paths.add(rel)
        rel_key = _path_lookup_key(rel)
        if f["status"] == "untracked":
            is_imp = (
                (rel_key in imported_lookup and rel_key not in written_lookup)
                or _is_imported_new_file(
                    root,
                    rel,
                    None,
                    cutoff_ts=cutoff_ts,
                    written_lookup=written_lookup,
                )
            )
            if is_imp:
                imported_files.append({
                    "path": rel,
                    "status": "imported",
                    "attribution": "imported_existing_file",
                    "imported": True,
                    "added": 0,
                    "deleted": 0,
                })
                continue
            untracked.append(rel)
            # `git diff --numstat HEAD` 不统计未追踪新增文件；补齐非二进制新文件的行数，与 RunChangeCard 的 +N -0 完全对齐
            try:
                fp = root / rel
                if fp.is_file() and not fp.is_symlink() and fp.stat().st_size <= 512 * 1024:
                    raw = fp.read_bytes()
                    if b"\x00" not in raw:
                        line_cnt = len(raw.decode("utf-8", errors="replace").splitlines())
                        f["added"] = line_cnt
                        added_total += line_cnt
            except OSError:
                pass
            genuine_files.append(f)
            continue

        a_n, d_n = stats_by_path.get(rel, (0, 0))
        if (
            rel_key in imported_lookup
            and rel_key not in written_lookup
            and d_n == 0
            and f["status"].startswith("A")
        ):
            imported_files.append({
                "path": rel,
                "status": "imported",
                "attribution": "imported_existing_file",
                "imported": True,
                "added": 0,
                "deleted": 0,
            })
            continue
        f["added"], f["deleted"] = a_n, d_n
        added_total += a_n
        deleted_total += d_n
        genuine_files.append(f)

    for p_key, (a_n, d_n) in stats_by_path.items():
        if p_key in seen_paths:
            continue
        if _path_lookup_key(p_key) in imported_lookup and _path_lookup_key(p_key) not in written_lookup and d_n == 0:
            continue
        added_total += a_n
        deleted_total += d_n

    all_files = genuine_files + imported_files
    genuine_count = len(genuine_files)
    imported_count = len(imported_files)
    if added_total or deleted_total or genuine_count:
        summary_text = f"+{added_total} -{deleted_total}"
    elif imported_count:
        summary_text = f"引入 {imported_count} 个文件"
    else:
        summary_text = "无改动"

    _, stat_text = _git("diff", "--stat", "HEAD")
    _, patch_text = _git("diff", "HEAD")
    patch_truncated = len(patch_text) > max_patch_chars

    return {
        "available": True,
        "branch": branch.strip(),
        "cwd": str(root),
        "changedCount": genuine_count,
        "filesChanged": genuine_count,
        "importedCount": imported_count,
        "added": added_total,
        "deleted": deleted_total,
        "removed": deleted_total,
        "summary": summary_text,
        "files": all_files[:80],
        "untracked": untracked[:40],
        "statText": stat_text.strip()[:4000],
        "patch": patch_text[:max_patch_chars],
        "patchTruncated": patch_truncated,
    }


def _kill_process_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=3.0, creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    else:
        # POSIX 子进程以 start_new_session=True 拉起时，pid 即进程组首领；向整个进程组发 SIGTERM -> SIGKILL 杜绝孤儿节点
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None
        if pgid and pgid == proc.pid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 0.35
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.03)
            if proc.poll() is None:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        pass
