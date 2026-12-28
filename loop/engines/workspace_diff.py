#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部 CLI 工作区文件快照、Git Worktree 差异采集与进程树安全终止。"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
import ast
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
import tempfile
import weakref
from typing import Any

if os.name == "nt":
    import _winapi
    import msvcrt

from .. import workbench as W
from .common import IS_WINDOWS, _CREATE_NO_WINDOW

_WS_SNAP_IGNORE_DIRS = {
    ".git", ".agents", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", "target", ".next", ".nuxt", ".cache", ".pytest_cache",
}
_WS_SNAP_RECORD_RE = re.compile(r"^会话记录(?: \((?:[2-9]|[1-9][0-9]+)\))?\.md$")
_WS_SNAP_MAX_FILES = 4000
_WS_SNAP_MAX_PATHS = 200_000
_WS_SNAP_MAX_FILE_BYTES = 4 * 1024 * 1024
_WS_SNAP_STREAM_CHUNK_BYTES = 1024 * 1024
# Scheduling hints only. Larger files and small trees keep the regular inspector.
_SMALL_READ_BYTES = 64 * 1024
_SCAN_WORKERS = 6
_SCAN_BATCH_FILES = 2048
_WS_SNAP_CONTENT_BUDGET_BYTES = 8 * 1024 * 1024
_WS_SNAP_SPILL_BUDGET_BYTES = 128 * 1024 * 1024
_IMPORTED_MTIME_GRACE_SEC = 2.0
_VOLUME_CASE_CACHE: dict[int, bool] = {}


def _is_case_insensitive_root(root: Path | None) -> bool:
    if IS_WINDOWS:
        return True
    if sys.platform != "darwin":
        return False
    if root is None:
        return True
    try:
        resolved = root.resolve()
        st = resolved.stat()
        dev = int(getattr(st, "st_dev", -1))
        if dev >= 0 and dev in _VOLUME_CASE_CACHE:
            return _VOLUME_CASE_CACHE[dev]
        swapped = resolved.name.swapcase()
        if swapped != resolved.name:
            alt = resolved.parent / swapped
            ci = alt.exists() and os.path.samefile(resolved, alt)
            if dev >= 0:
                _VOLUME_CASE_CACHE[dev] = ci
            return ci
    except OSError:
        pass
    return True


def _is_junction(path: Path) -> bool:
    try:
        is_j = getattr(path, "is_junction", None)
        if callable(is_j):
            return bool(is_j())
    except OSError:
        pass
    return False


def _stream_sha256_file(path: Path, *, chunk_bytes: int = _WS_SNAP_STREAM_CHUNK_BYTES) -> tuple[str, int, bool, int]:
    """Stream-hash a file in bounded chunks without loading the whole body into memory."""
    hasher = hashlib.sha256()
    total = 0
    is_binary = False
    buf_size = max(64 * 1024, int(chunk_bytes))
    with path.open("rb") as stream:
        while True:
            chunk = stream.read(buf_size)
            if not chunk:
                break
            if not is_binary and b"\x00" in chunk:
                is_binary = True
            hasher.update(chunk)
            total += len(chunk)
    return hasher.hexdigest(), total, is_binary, total


def _inspect_file_content(
    path: Path,
    *,
    retain_bytes: bool = True,
) -> tuple[bytes | dict[str, Any] | None, float | None, int | None, str | None, int, str | None, int]:
    """Read/hash a single path distinguishing absent, symlink, large (streaming SHA-256), and unreadable."""
    try:
        if path.is_symlink():
            try:
                lst = path.lstat()
                mtime_l: float | None = float(lst.st_mtime)
                mtime_ns_l: int | None = int(lst.st_mtime_ns)
            except OSError:
                mtime_l = None
                mtime_ns_l = None
            try:
                link_target: str | None = os.readlink(path)
            except OSError:
                link_target = None
            meta_l: dict[str, Any] = {"kind": "symlink", "hash": None}
            if link_target is not None:
                meta_l["linkTarget"] = link_target
            return meta_l, mtime_l, mtime_ns_l, None, 0, None, 0
    except OSError as exc:
        return None, None, None, None, 0, f"lstat_failed:{exc}", 0

    try:
        st = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None, None, None, None, 0, None, 0
    except OSError as exc:
        return None, None, None, None, 0, f"stat_failed:{exc}", 0

    if not stat.S_ISREG(st.st_mode):
        return None, None, None, None, 0, None, 0

    size = int(st.st_size)
    mtime = float(st.st_mtime)
    mtime_ns = int(st.st_mtime_ns)

    if size > _WS_SNAP_MAX_FILE_BYTES:
        try:
            digest, actual_size, is_binary, bytes_read = _stream_sha256_file(path)
        except (FileNotFoundError, NotADirectoryError):
            return None, None, None, None, 0, None, 0
        except OSError as exc:
            return None, mtime, mtime_ns, None, size, f"digest_read_failed:{exc}", 0
        meta_big: dict[str, Any] = {
            "kind": "large",
            "hash": digest,
            "bytes": actual_size,
            "binary": is_binary,
        }
        return meta_big, mtime, mtime_ns, digest, actual_size, None, bytes_read

    if retain_bytes:
        try:
            raw = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return None, None, None, None, 0, None, 0
        except OSError as exc:
            return None, mtime, mtime_ns, None, size, f"read_failed:{exc}", 0
        digest = hashlib.sha256(raw).hexdigest()
        return raw, mtime, mtime_ns, digest, len(raw), None, len(raw)

    try:
        digest, actual_size, _is_binary, bytes_read = _stream_sha256_file(path)
    except (FileNotFoundError, NotADirectoryError):
        return None, None, None, None, 0, None, 0
    except OSError as exc:
        return None, mtime, mtime_ns, None, size, f"read_failed:{exc}", 0
    return None, mtime, mtime_ns, digest, actual_size, None, bytes_read


def _should_ignore_snapshot_rel(rel: str) -> bool:
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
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
    raw, mtime, _mtime_ns, _digest, _size, err, _bytes_read = _inspect_file_content(path, retain_bytes=True)
    if err is not None:
        return {"kind": "unreadable", "hash": None, "error": err}, mtime
    return raw, mtime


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


def _path_lookup_key(rel: str, *, case_insensitive: bool | None = None) -> str:
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    ci = IS_WINDOWS if case_insensitive is None else bool(case_insensitive)
    return norm.casefold() if ci else norm


def _build_path_lookup(
    cwd: Path,
    paths: Iterable[str] | None,
    *,
    case_insensitive: bool | None = None,
) -> set[str]:
    out: set[str] = set()
    if not paths:
        return out
    ci = _is_case_insensitive_root(cwd) if case_insensitive is None else bool(case_insensitive)
    for raw in paths:
        norm = _normalize_rel_path(cwd, raw)
        if norm:
            out.add(_path_lookup_key(norm, case_insensitive=ci))
    return out


def _build_imported_baselines_lookup(
    cwd: Path,
    imported_baselines: Mapping[str, Any] | None,
    *,
    case_insensitive: bool | None = None,
) -> dict[str, bytes | dict[str, Any]]:
    """Normalize observed copy/extract post-copy baseline versions keyed by canonical relative path."""
    out: dict[str, bytes | dict[str, Any]] = {}
    if not imported_baselines:
        return out
    ci = _is_case_insensitive_root(cwd) if case_insensitive is None else bool(case_insensitive)
    for raw_path, val in imported_baselines.items():
        norm = _normalize_rel_path(cwd, raw_path)
        if not norm:
            continue
        key = _path_lookup_key(norm, case_insensitive=ci)
        if isinstance(val, (bytes, bytearray)):
            out[key] = bytes(val)
        elif isinstance(val, str):
            out[key] = val.encode("utf-8")
        elif isinstance(val, Path):
            raw_b, _mt, _mns, _dg, _sz, err, _br = _inspect_file_content(val, retain_bytes=True)
            if err is None and raw_b is not None:
                out[key] = raw_b
        elif isinstance(val, dict):
            if isinstance(val.get("bytes"), (bytes, bytearray)):
                out[key] = bytes(val["bytes"])
            elif val.get("kind") in {"large", "symlink"}:
                out[key] = dict(val)
    return out


def capture_imported_baseline(
    cwd: str | Path,
    rel_or_abs_path: str | Path,
) -> tuple[str, bytes | dict[str, Any]] | None:
    """Capture a reliable post-copy/post-extract baseline version for a target path inside `cwd`."""
    root = Path(cwd)
    norm = _normalize_rel_path(root, str(rel_or_abs_path))
    if not norm:
        return None
    raw, _mt, _mns, _dg, _sz, err, _br = _inspect_file_content(root / norm, retain_bytes=True)
    if err is not None or raw is None:
        return None
    return norm, raw


_SHUTIL_COPY_RE = re.compile(
    r"shutil\.(?:copy2|copyfile|copy)\s*\(\s*(r?(?:'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"))\s*,\s*(r?(?:'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"))",
)


def _decode_py_string_literal(raw_lit: str) -> str:
    try:
        val = ast.literal_eval(raw_lit)
        if isinstance(val, str):
            return val
    except (SyntaxError, ValueError):
        pass
    return raw_lit.lstrip("rR").strip("'\"")
_COPY_TOOL_NAMES = frozenset({
    "copy_file", "copy", "cp", "copy_item", "import_file", "extract_archive", "unzip",
})
_COPY_SRC_KEYS = ("source", "src", "from", "from_path", "fromPath", "source_path", "sourcePath", "SourcePath")
_COPY_DST_KEYS = ("destination", "dest", "dst", "to", "to_path", "toPath", "target", "target_path", "targetPath", "Destination", "path", "Path")


def _split_shell_tokens(segment: str) -> list[str]:
    out: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i = 0
    n = len(segment)
    while i < n:
        ch = segment[i]
        if quote is not None:
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n and segment[i + 1] in ('"', "\\"):
                cur.append(segment[i + 1])
                i += 1
            else:
                cur.append(ch)
        else:
            if ch in ("'", '"'):
                quote = ch
            elif ch.isspace():
                if cur:
                    out.append("".join(cur))
                    cur = []
            else:
                cur.append(ch)
        i += 1
    if cur:
        out.append("".join(cur))
    return out


def _extract_copy_pairs_from_argv(argv: list[str]) -> list[tuple[str, str]]:
    if not argv:
        return []
    cmd_full = " ".join(argv)
    pairs: list[tuple[str, str]] = []
    for m in _SHUTIL_COPY_RE.finditer(cmd_full):
        pairs.append((_decode_py_string_literal(m.group(1)), _decode_py_string_literal(m.group(2))))

    head = Path(argv[0]).name.lower()
    if head in {"cp", "cp.exe"}:
        pos: list[str] = []
        skip_next = False
        for tok in argv[1:]:
            if skip_next:
                skip_next = False
                continue
            if tok in {"-t", "--target-directory"}:
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            pos.append(tok)
        if len(pos) >= 2:
            dst = pos[-1]
            for src in pos[:-1]:
                pairs.append((src, dst))
    elif head in {"copy-item", "cpi", "copy", "xcopy", "xcopy.exe"}:
        src_val = ""
        dst_val = ""
        pos = []
        i = 1
        while i < len(argv):
            tok = argv[i]
            low = tok.lower()
            if low in {"-path", "-literalpath"} and i + 1 < len(argv):
                src_val = argv[i + 1]
                i += 2
                continue
            if low in {"-destination"} and i + 1 < len(argv):
                dst_val = argv[i + 1]
                i += 2
                continue
            if tok.startswith("-") or (head in {"copy", "xcopy", "xcopy.exe"} and tok.startswith("/")):
                i += 1
                continue
            pos.append(tok)
            i += 1
        if src_val and dst_val:
            pairs.append((src_val, dst_val))
        elif len(pos) >= 2:
            pairs.append((pos[0], pos[1]))
    elif head in {"powershell", "powershell.exe", "pwsh", "pwsh.exe", "cmd", "cmd.exe", "bash", "bash.exe", "sh", "zsh"}:
        for tok in argv[1:]:
            if tok.startswith("-") or tok.startswith("/"):
                continue
            pairs.extend(_extract_copy_pairs_from_command_str(tok))
    return pairs


def _extract_copy_pairs_from_command_str(cmd: str) -> list[tuple[str, str]]:
    if not isinstance(cmd, str) or not cmd.strip():
        return []
    pairs: list[tuple[str, str]] = []
    for m in _SHUTIL_COPY_RE.finditer(cmd):
        pairs.append((_decode_py_string_literal(m.group(1)), _decode_py_string_literal(m.group(2))))
    for seg in re.split(r"(?:&&|\|\||;|\r?\n)+", cmd):
        toks = _split_shell_tokens(seg.strip())
        if len(toks) >= 3:
            head = Path(toks[0]).name.lower()
            if head in {"cp", "cp.exe", "copy-item", "cpi", "copy", "xcopy", "xcopy.exe"}:
                pairs.extend(_extract_copy_pairs_from_argv(toks))
    return pairs


def _resolve_copy_pair_baseline(
    cwd: Path,
    raw_src: str,
    raw_dst: str,
    *,
    before_files: Mapping[str, Any] | None = None,
    written_lookup: set[str] | None = None,
    turn_started_at: float | None = None,
    case_insensitive: bool | None = None,
) -> tuple[str, bytes | dict[str, Any]] | None:
    src_s = str(raw_src or "").strip().strip('"').strip("'")
    dst_s = str(raw_dst or "").strip().strip('"').strip("'")
    if not src_s or not dst_s:
        return None
    ci = _is_case_insensitive_root(cwd) if case_insensitive is None else bool(case_insensitive)
    src_p = Path(src_s) if Path(src_s).is_absolute() else (cwd / src_s)
    dst_p = Path(dst_s) if Path(dst_s).is_absolute() else (cwd / dst_s)
    if dst_s.endswith(("/", "\\")) or dst_p.is_dir():
        dst_p = dst_p / src_p.name
    dst_rel = _normalize_rel_path(cwd, str(dst_p))
    if not dst_rel:
        return None
    # Do not overwrite an existing file's pre-turn baseline with a copy baseline
    if before_files is not None and dst_rel in before_files:
        return None

    # Source provenance check: only count as imported baseline if source is outside cwd OR pre-existing
    src_rel = _normalize_rel_path(cwd, str(src_p))
    if src_rel:
        src_key = _path_lookup_key(src_rel, case_insensitive=ci)
        if written_lookup and src_key in written_lookup:
            return None
        existed_before = bool(before_files is not None and src_rel in before_files)
        if not existed_before:
            if turn_started_at is None:
                return None
            try:
                st_s = src_p.stat()
                if float(st_s.st_mtime) >= float(turn_started_at) - _IMPORTED_MTIME_GRACE_SEC:
                    return None
            except OSError:
                return None

    # Prefer reading the untouched source file (gives exact post-copy baseline even if same command also edited dst!)
    if src_p.is_file():
        raw_s, _mt, _mns, _dg, _sz, err_s, _br = _inspect_file_content(src_p, retain_bytes=True)
        if err_s is None and raw_s is not None:
            return dst_rel, raw_s
    # Fallback: read target right after copy step completed
    target_p = cwd / dst_rel
    if target_p.is_file():
        raw_d, _mt, _mns, _dg, _sz, err_d, _br = _inspect_file_content(target_p, retain_bytes=True)
        if err_d is None and raw_d is not None:
            return dst_rel, raw_d
    return None


def extract_copy_baselines_from_command(
    cmd_or_argv: str | list[str] | tuple[str, ...],
    cwd: str | Path,
    *,
    before_files: Mapping[str, Any] | None = None,
    written_paths: Iterable[str] | None = None,
    turn_started_at: float | None = None,
) -> dict[str, bytes | dict[str, Any]]:
    """Extract reliable post-copy/extract baseline versions from an observed copy command or argv."""
    root = Path(cwd)
    if not root.is_dir():
        return {}
    ci = _is_case_insensitive_root(root)
    written_lookup = _build_path_lookup(root, written_paths, case_insensitive=ci)
    if isinstance(cmd_or_argv, str):
        pairs = _extract_copy_pairs_from_command_str(cmd_or_argv)
    elif isinstance(cmd_or_argv, (list, tuple)):
        pairs = _extract_copy_pairs_from_argv([str(x) for x in cmd_or_argv])
    else:
        return {}
    out: dict[str, bytes | dict[str, Any]] = {}
    for raw_src, raw_dst in pairs:
        res = _resolve_copy_pair_baseline(
            root,
            raw_src,
            raw_dst,
            before_files=before_files,
            written_lookup=written_lookup,
            turn_started_at=turn_started_at,
            case_insensitive=ci,
        )
        if res is not None:
            out.setdefault(res[0], res[1])
    return out


def extract_copy_baselines_from_step(
    ev: Mapping[str, Any],
    cwd: str | Path,
    *,
    before_files: Mapping[str, Any] | None = None,
    written_paths: Iterable[str] | None = None,
    turn_started_at: float | None = None,
) -> dict[str, bytes | dict[str, Any]]:
    """Extract reliable post-copy baselines from a completed CLI tool/shell step event."""
    if not cwd or not isinstance(ev, Mapping):
        return {}
    root = Path(cwd)
    if not root.is_dir():
        return {}
    raw_tool = str(ev.get("tool") or "").strip().lower()
    if ":" in raw_tool:
        raw_tool = raw_tool.rsplit(":", 1)[-1]
    if "." in raw_tool:
        raw_tool = raw_tool.rsplit(".", 1)[-1]
    args = ev.get("args") if isinstance(ev.get("args"), Mapping) else {}
    if not args and isinstance(ev.get("detail"), str):
        det_s = ev["detail"].strip()
        if det_s.startswith("{"):
            try:
                parsed_det = json.loads(det_s)
                if isinstance(parsed_det, Mapping):
                    args = parsed_det
            except ValueError:
                pass
    ci = _is_case_insensitive_root(root)
    written_lookup = _build_path_lookup(root, written_paths, case_insensitive=ci)

    out: dict[str, bytes | dict[str, Any]] = {}
    if raw_tool in _COPY_TOOL_NAMES:
        src_val = next((str(args[k]) for k in _COPY_SRC_KEYS if isinstance(args.get(k), str) and args[k].strip()), "")
        dst_val = next((str(args[k]) for k in _COPY_DST_KEYS if isinstance(args.get(k), str) and args[k].strip()), "")
        if src_val and dst_val:
            res = _resolve_copy_pair_baseline(
                root,
                src_val,
                dst_val,
                before_files=before_files,
                written_lookup=written_lookup,
                turn_started_at=turn_started_at,
                case_insensitive=ci,
            )
            if res is not None:
                out.setdefault(res[0], res[1])
        return out

    # Shell execution tools: inspect command line / argv for reliable copy commands
    for cmd_key in ("CommandLine", "command_line", "command", "cmd", "script"):
        cmd_val = args.get(cmd_key)
        if isinstance(cmd_val, str) and cmd_val.strip():
            out.update(
                extract_copy_baselines_from_command(
                    cmd_val,
                    root,
                    before_files=before_files,
                    written_paths=written_paths,
                    turn_started_at=turn_started_at,
                )
            )
    argv_val = args.get("argv")
    if isinstance(argv_val, list) and argv_val:
        out.update(
            extract_copy_baselines_from_command(
                argv_val,
                root,
                before_files=before_files,
                written_paths=written_paths,
                turn_started_at=turn_started_at,
            )
        )
    return out


def _raw_versions_equal(a: bytes | dict[str, Any] | None, b: bytes | dict[str, Any] | None) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    if isinstance(a, bytes) and isinstance(b, bytes):
        return a == b
    if isinstance(a, dict) and isinstance(b, dict):
        if a.get("kind") != b.get("kind"):
            return False
        if a.get("kind") == "large":
            ah, bh = a.get("hash"), b.get("hash")
            if ah is None or bh is None:
                return False
            return ah == bh and a.get("bytes") == b.get("bytes")
        if a.get("kind") == "symlink":
            return a.get("linkTarget") == b.get("linkTarget")
        if a.get("kind") == "unloaded":
            ah, bh = a.get("hash"), b.get("hash")
            return bool(ah and bh and ah == bh)
        return a == b
    if isinstance(a, dict) and isinstance(b, bytes):
        ah = a.get("hash")
        if ah and a.get("kind") in {"unloaded", "large"}:
            return hashlib.sha256(b).hexdigest() == ah and (a.get("bytes") is None or a.get("bytes") == len(b))
        return False
    if isinstance(b, dict) and isinstance(a, bytes):
        bh = b.get("hash")
        if bh and b.get("kind") in {"unloaded", "large"}:
            return hashlib.sha256(a).hexdigest() == bh and (b.get("bytes") is None or b.get("bytes") == len(a))
        return False
    return False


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
    case_insensitive: bool | None = None,
) -> bool:
    ci = _is_case_insensitive_root(root) if case_insensitive is None else bool(case_insensitive)
    if _path_lookup_key(rel, case_insensitive=ci) in written_lookup:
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


def _open_snapshot_fd(path: str) -> int:
    """Open a discovered ordinary file without following a replacement link."""
    if os.name != "nt":
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    # Windows has no O_NOFOLLOW. Share reads, writes and renames with editors.
    share_read_write_delete = 0x01 | 0x02 | 0x04
    open_reparse_point = 0x00200000
    handle = _winapi.CreateFile(path, _winapi.GENERIC_READ, share_read_write_delete, 0,
                                _winapi.OPEN_EXISTING, open_reparse_point, 0)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise


def _small_file_version(path: str, size: int):
    # Directory metadata sizes the read only. Get timestamps and bytes from
    # the same handle, including for files whose mtime has been restored.
    try:
        fd = _open_snapshot_fd(path)
        try:
            st = os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_size != size
                    or (os.name == "nt" and st.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                return None
            raw = os.read(fd, size + 1)
            if len(raw) != size or os.read(fd, 1):
                return None
        finally:
            os.close(fd)
    except OSError:
        return None  # Let the regular inspector distinguish missing, links and read failures.
    return raw, st.st_mtime, st.st_mtime_ns, hashlib.sha256(raw).hexdigest(), size, None, size


def _prefetch_small(entry):
    _, path, link, size, _, _ = entry
    if not link and size <= _SMALL_READ_BYTES and size <= _WS_SNAP_MAX_FILE_BYTES:
        return _small_file_version(path, size)
    return None


def _read_small_batch(batch):
    return [_prefetch_small(entry) for entry in batch]


def _snapshot_reads(discovered):
    """Only prefetch bytes. The owner assigns cache/spill budgets and commits in order."""
    if len(discovered) < 128:
        # Avoid thread startup and batching overhead for short listings.
        for entry in discovered:
            yield entry, None
        return
    if os.name != "nt":
        # Avoid contending on the GIL for short, cached POSIX reads.
        for entry in discovered:
            yield entry, _prefetch_small(entry)
        return

    with ThreadPoolExecutor(max_workers=_SCAN_WORKERS, thread_name_prefix="snapshot") as pool:
        pos = 0
        while pos < len(discovered):
            # Bound both queued work and transient body memory to one stream chunk.
            end, budget = pos, _WS_SNAP_STREAM_CHUNK_BYTES
            stop = min(pos + _SCAN_BATCH_FILES, len(discovered))
            while end < stop:
                size = discovered[end][3]
                if size <= _SMALL_READ_BYTES:
                    if size > budget and end > pos:
                        break
                    budget -= size
                end += 1
            step = (end - pos + _SCAN_WORKERS - 1) // _SCAN_WORKERS
            batches = [discovered[i:min(i + step, end)] for i in range(pos, end, step)]
            for batch, versions in zip(batches, pool.map(_read_small_batch, batches)):
                yield from zip(batch, versions)
            pos = end


class _BodyStore:
    """Snapshot-owned overflow bytes. The temporary file dies with its last user."""
    def __init__(self):
        self.stream = tempfile.TemporaryFile()
        weakref.finalize(self, self.stream.close)

    def append(self, raw: bytes) -> int:
        offset = self.stream.seek(0, os.SEEK_END)
        self.stream.write(raw)
        return offset

    def read(self, entry: dict[str, Any]) -> bytes | None:
        try:
            self.stream.seek(entry["bodyOffset"])
            raw = self.stream.read(entry["size"])
        except (OSError, ValueError):
            return None
        return raw if hashlib.sha256(raw).hexdigest() == entry["hash"] else None


def snapshot_workspace_files(
    cwd: str | Path,
    *,
    reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """采集单轮 CLI 运行前/后的工作目录轻量快照（Git 仓库走快速状态索引，普通目录全量收齐元数据并按预算缓存正文/流式摘要）。"""
    t0 = time.perf_counter()
    root = Path(cwd)
    if not root.is_dir():
        return {
            "mode": "none",
            "root": str(root),
            "capturedAt": time.time(),
            "files": {},
            "incomplete": False,
            "truncated": False,
            "unverifiedPaths": [],
            "unreadableDirs": [],
            "scanStats": {"totalFiles": 0, "bytesRead": 0, "contentCachedBytes": 0, "elapsedMs": 0.0},
        }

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
            unverified_paths: list[str] = []
            bytes_read_total = 0
            content_cached_bytes = 0
            for rel in sorted(dirty_paths):
                raw, mtime, mtime_ns, digest, size, err, b_read = _inspect_file_content(root / rel, retain_bytes=True)
                bytes_read_total += b_read
                if err is not None:
                    files[rel] = {
                        "absent": False,
                        "kind": "unreadable",
                        "unverified": True,
                        "error": err,
                        "size": size,
                        "bytes": None,
                        "hash": None,
                        "mtime": mtime,
                        "mtimeNs": mtime_ns,
                    }
                    unverified_paths.append(rel)
                elif raw is None:
                    files[rel] = {"absent": True, "kind": "absent", "bytes": None, "hash": None, "mtime": None, "mtimeNs": None}
                elif isinstance(raw, dict):
                    files[rel] = {
                        "absent": False,
                        "kind": str(raw.get("kind") or "large"),
                        "size": int(raw.get("bytes") or size),
                        "bytes": raw,
                        "hash": raw.get("hash"),
                        "mtime": mtime,
                        "mtimeNs": mtime_ns,
                    }
                else:
                    content_cached_bytes += len(raw)
                    files[rel] = {
                        "absent": False,
                        "kind": "file",
                        "size": len(raw),
                        "bytes": raw,
                        "hash": digest or hashlib.sha256(raw).hexdigest(),
                        "mtime": mtime,
                        "mtimeNs": mtime_ns,
                    }
            return {
                "mode": "git",
                "root": str(root),
                "capturedAt": time.time(),
                "gitBin": git_bin,
                "head": head,
                "branch": branch,
                "files": files,
                "incomplete": bool(unverified_paths),
                "truncated": False,
                "unverifiedPaths": sorted(unverified_paths),
                "unreadableDirs": [],
                "scanStats": {
                    "totalFiles": len(files),
                    "bytesRead": bytes_read_total,
                    "contentCachedBytes": content_cached_bytes,
                    "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 2),
                },
            }

    # 普通非 Git 会话工作目录：先全量收齐轻量路径与 stat 元数据（不再在 4,000 处静默丢文件），
    # 正文按内存预算保留，超出预算时流式校验 SHA-256 而不将全部正文塞入内存。
    discovered: list[tuple[str, str, bool, int, float | None, int | None]] = []
    unverified_paths = []
    unreadable_dirs: list[str] = []
    files = {}
    truncated = False

    pending_dirs: list[tuple[Path, str]] = [(root, "")]
    while pending_dirs and not truncated:
        cur_dir, rel_prefix = pending_dirs.pop()
        try:
            with os.scandir(str(cur_dir)) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            unreadable_dirs.append(rel_prefix or ".")
            continue

        sub_dirs: list[tuple[Path, str]] = []
        for entry in entries:
            name = entry.name
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if _should_ignore_snapshot_rel(rel):
                continue
            entry_path = entry.path
            try:
                is_link = entry.is_symlink()
            except OSError as exc:
                files[rel] = {
                    "absent": False,
                    "kind": "unreadable",
                    "unverified": True,
                    "error": f"lstat_failed:{exc}",
                    "size": 0,
                    "mtime": None,
                    "mtimeNs": None,
                    "hash": None,
                    "bytes": None,
                    "contentLoaded": False,
                }
                unverified_paths.append(rel)
                continue

            if not is_link:
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    is_dir = False
                if is_dir:
                    subdir = Path(entry_path)
                    if name not in _WS_SNAP_IGNORE_DIRS and not _is_junction(subdir):
                        sub_dirs.append((subdir, rel))
                    continue

            if len(discovered) >= _WS_SNAP_MAX_PATHS:
                truncated = True
                break

            if is_link:
                try:
                    lst = entry.stat(follow_symlinks=False)
                    discovered.append((rel, entry_path, True, 0, float(lst.st_mtime), int(lst.st_mtime_ns)))
                except (FileNotFoundError, NotADirectoryError):
                    continue
                except OSError as exc:
                    files[rel] = {
                        "absent": False,
                        "kind": "unreadable",
                        "unverified": True,
                        "error": f"lstat_failed:{exc}",
                        "size": 0,
                        "mtime": None,
                        "mtimeNs": None,
                        "hash": None,
                        "bytes": None,
                        "contentLoaded": False,
                    }
                    unverified_paths.append(rel)
                continue

            try:
                st = entry.stat(follow_symlinks=False)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                files[rel] = {
                    "absent": False,
                    "kind": "unreadable",
                    "unverified": True,
                    "error": f"stat_failed:{exc}",
                    "size": 0,
                    "mtime": None,
                    "mtimeNs": None,
                    "hash": None,
                    "bytes": None,
                    "contentLoaded": False,
                }
                unverified_paths.append(rel)
                continue

            if not stat.S_ISREG(st.st_mode):
                continue
            discovered.append((rel, entry_path, False, int(st.st_size), float(st.st_mtime), int(st.st_mtime_ns)))

        for sub in reversed(sub_dirs):
            pending_dirs.append(sub)

    ref_files = reference.get("files") if (isinstance(reference, dict) and reference.get("mode") == "fs") else None
    overflow = None
    content_cached_bytes = 0
    bytes_read_total = 0
    spilled_bytes = 0

    for (rel, full_path, is_link, size, mtime, mtime_ns), version in _snapshot_reads(discovered):
        if is_link:
            raw_l, mt_l, mns_l, _dg, _sz, err_l, _br = _inspect_file_content(Path(full_path), retain_bytes=False)
            if err_l is not None:
                files[rel] = {
                    "absent": False,
                    "kind": "unreadable",
                    "unverified": True,
                    "error": err_l,
                    "size": 0,
                    "mtime": mtime,
                    "mtimeNs": mtime_ns,
                    "hash": None,
                    "bytes": None,
                    "contentLoaded": False,
                }
                unverified_paths.append(rel)
            elif raw_l is not None:
                files[rel] = {
                    "absent": False,
                    "kind": "symlink",
                    "size": 0,
                    "mtime": mt_l if mt_l is not None else mtime,
                    "mtimeNs": mns_l if mns_l is not None else mtime_ns,
                    "hash": None,
                    "bytes": raw_l,
                    "contentLoaded": False,
                }
            continue

        # Verify every file, streaming large files and anything beyond the
        # temporary storage budget. Hash-only versions are never called empty.
        want_body = size <= _WS_SNAP_MAX_FILE_BYTES and (
            content_cached_bytes + size <= _WS_SNAP_CONTENT_BUDGET_BYTES
            or spilled_bytes + size <= _WS_SNAP_SPILL_BUDGET_BYTES
        )
        if version is None:
            version = _inspect_file_content(Path(full_path), retain_bytes=want_body)
        raw_c, mt_c, mns_c, digest_c, size_c, err_c, b_read = version
        if not want_body and isinstance(raw_c, bytes):
            raw_c = None
        bytes_read_total += b_read
        if err_c is not None:
            files[rel] = {
                "absent": False,
                "kind": "unreadable",
                "unverified": True,
                "error": err_c,
                "size": size,
                "mtime": mt_c if mt_c is not None else mtime,
                "mtimeNs": mns_c if mns_c is not None else mtime_ns,
                "hash": None,
                "bytes": None,
                "contentLoaded": False,
            }
            unverified_paths.append(rel)
            continue
        if raw_c is None and digest_c is None and size_c == 0 and mt_c is None:
            # File vanished / moved during scan
            continue
        extra = {}
        if isinstance(raw_c, bytes):
            previous = (ref_files or {}).get(rel) or {}
            # Size and timestamps can both survive a rewrite. Reuse only verified bodies.
            same = digest_c == previous.get("hash") and size_c == previous.get("size")
            if content_cached_bytes + len(raw_c) <= _WS_SNAP_CONTENT_BUDGET_BYTES:
                content_cached_bytes += len(raw_c)
                if same and isinstance(previous.get("bytes"), bytes):
                    raw_c = previous["bytes"]
            elif same and "bodyStore" in previous:
                extra = {k: previous[k] for k in ("bodyStore", "bodyOffset")}
                raw_c = None
            else:
                try:
                    if overflow is None:
                        overflow = _BodyStore()
                    extra = {"bodyStore": overflow, "bodyOffset": overflow.append(raw_c)}
                    spilled_bytes += len(raw_c)
                except OSError:
                    pass  # Digest still identifies edits. Report unavailable bodies below.
                raw_c = None
        entry_kind = "large" if size_c > _WS_SNAP_MAX_FILE_BYTES else "file"
        if isinstance(raw_c, dict) and raw_c.get("kind") in {"large", "symlink"}:
            # The inspected path may have become a link after scandir.
            entry_kind = raw_c["kind"]
        files[rel] = {
            "absent": False,
            **extra,
            "kind": entry_kind,
            "size": size_c,
            "mtime": mt_c if mt_c is not None else mtime,
            "mtimeNs": mns_c if mns_c is not None else mtime_ns,
            "hash": digest_c,
            "bytes": raw_c,
            "contentLoaded": isinstance(raw_c, bytes),
        }

    incomplete = bool(truncated or unverified_paths or unreadable_dirs)
    return {
        "mode": "fs",
        "root": str(root),
        "capturedAt": time.time(),
        "head": "",
        "branch": "",
        "files": files,
        "incomplete": incomplete,
        "truncated": truncated,
        "unverifiedPaths": sorted(set(unverified_paths)),
        "unreadableDirs": sorted(set(unreadable_dirs)),
        "scanStats": {
            "totalFiles": len(files),
            "bytesRead": bytes_read_total,
            "contentCachedBytes": content_cached_bytes,
            "elapsedMs": round((time.perf_counter() - t0) * 1000.0, 2),
        },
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
    imported_baselines: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """比较 CLI 运行前/后快照，生成精确单轮文件变更明细（完整保留全部变更路径，分离预览与落库，诚实标记扫描不完整项）。"""
    root = Path(cwd)
    mode = after.get("mode") or before.get("mode") or "none"
    ci = _is_case_insensitive_root(root)
    raw_cutoff = turn_started_at if turn_started_at is not None else before.get("capturedAt")
    cutoff_ts = float(raw_cutoff) if isinstance(raw_cutoff, (int, float)) else None
    written_lookup = _build_path_lookup(root, written_paths, case_insensitive=ci)
    baseline_lookup = _build_imported_baselines_lookup(root, imported_baselines, case_insensitive=ci)

    genuine_changes: list[dict[str, Any]] = []
    genuine_summary_files: list[dict[str, Any]] = []
    imported_changes: list[dict[str, Any]] = []
    imported_summary_files: list[dict[str, Any]] = []
    patches: list[str] = []
    patch_chars = 0
    patch_truncated = False
    added_total = 0
    deleted_total = 0

    unverified_paths: set[str] = set()
    scan_issues: list[dict[str, Any]] = []
    seen_issues: set[tuple[str, str | None]] = set()
    scan_incomplete = bool(before.get("incomplete") or after.get("incomplete"))

    def _add_issue(code: str, path: str | None = None, detail: str = "") -> None:
        nonlocal scan_incomplete
        scan_incomplete = True
        key = (code, path)
        if key in seen_issues:
            return
        seen_issues.add(key)
        item: dict[str, Any] = {"code": code, "path": path}
        if detail:
            item["detail"] = detail
        scan_issues.append(item)
        if path:
            unverified_paths.add(path)

    for p in (before.get("unverifiedPaths") or ()):
        _add_issue("file_read_failed", str(p), "before snapshot read failed")
    for p in (after.get("unverifiedPaths") or ()):
        _add_issue("file_read_failed", str(p), "after snapshot read failed")
    for d in (before.get("unreadableDirs") or ()):
        _add_issue("dir_read_failed", str(d), "before directory scan failed")
    for d in (after.get("unreadableDirs") or ()):
        _add_issue("dir_read_failed", str(d), "after directory scan failed")
    if before.get("truncated"):
        _add_issue("snapshot_truncated", None, "before snapshot hit path ceiling")
    if after.get("truncated"):
        _add_issue("snapshot_truncated", None, "after snapshot hit path ceiling")

    def _append_patch(p_txt: str) -> None:
        nonlocal patch_chars, patch_truncated
        if not p_txt:
            return
        if patch_truncated:
            return
        if patch_chars + len(p_txt) > max_patch_chars:
            remaining = max(0, max_patch_chars - patch_chars)
            if remaining > 0:
                patches.append(p_txt[:remaining])
                patch_chars += remaining
            patch_truncated = True
            return
        patches.append(p_txt)
        patch_chars += len(p_txt)

    def _record_entry(
        rel: str,
        b_raw: bytes | dict[str, Any] | None,
        a_raw: bytes | dict[str, Any] | None,
        a_entry: dict[str, Any] | None,
    ) -> None:
        nonlocal added_total, deleted_total
        rel_key = _path_lookup_key(rel, case_insensitive=ci)
        if b_raw is None and a_raw is not None:
            imp_base = baseline_lookup.get(rel_key)
            if imp_base is not None:
                if _raw_versions_equal(imp_base, a_raw):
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
                # Reliable copy/extract baseline existed and file was subsequently edited in the same turn -> net edit only
                add_n, del_n, p_txt = _line_diff_stats(imp_base, a_raw, rel)
                added_total += add_n
                deleted_total += del_n
                _append_patch(p_txt)
                genuine_changes.append({
                    "path": rel,
                    "status": "added",
                    "attribution": "imported_then_edited",
                    "added": add_n,
                    "deleted": del_n,
                    "importedBaselineLines": _count_text_lines(imp_base),
                    "importedBaselineBytes": imp_base,
                    "beforeBytes": b_raw,
                    "afterBytes": a_raw,
                })
                genuine_summary_files.append({
                    "path": rel,
                    "status": "added",
                    "attribution": "imported_then_edited",
                    "added": add_n,
                    "deleted": del_n,
                })
                return

            if _is_imported_new_file(
                root,
                rel,
                a_entry,
                cutoff_ts=cutoff_ts,
                written_lookup=written_lookup,
                case_insensitive=ci,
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
        _append_patch(p_txt)
        genuine_changes.append({
            "path": rel,
            "status": status,
            "added": add_n,
            "deleted": del_n,
            "beforeBytes": b_raw,
            "afterBytes": a_raw,
        })
        genuine_summary_files.append({"path": rel, "status": status, "added": add_n, "deleted": del_n})

    def _entry_is_unreadable(entry: dict[str, Any] | None) -> bool:
        if not isinstance(entry, dict):
            return False
        if entry.get("unverified") or entry.get("kind") == "unreadable":
            return True
        raw_v = entry.get("bytes")
        return isinstance(raw_v, dict) and raw_v.get("kind") == "unreadable"

    def _materialize_before_raw(entry: dict[str, Any] | None) -> bytes | dict[str, Any] | None:
        if entry is None or entry.get("absent"):
            return None
        raw_v = entry.get("bytes")
        if raw_v is not None:
            return raw_v
        kind = str(entry.get("kind") or "file")
        if kind == "large":
            return {"kind": "large", "hash": entry.get("hash"), "bytes": int(entry.get("size") or 0)}
        if kind == "symlink":
            return {"kind": "symlink", "hash": None}
        if "bodyStore" in entry:
            raw = entry["bodyStore"].read(entry)
            if raw is not None:
                return raw
        return {"kind": "unloaded", "hash": entry.get("hash"), "bytes": int(entry.get("size") or 0)}

    def _materialize_after_raw(rel: str, entry: dict[str, Any] | None) -> tuple[bytes | dict[str, Any] | None, str | None]:
        if entry is None or entry.get("absent"):
            return None, None
        raw_v = entry.get("bytes")
        if raw_v is not None:
            return raw_v, None
        kind = str(entry.get("kind") or "file")
        if kind == "large":
            return {"kind": "large", "hash": entry.get("hash"), "bytes": int(entry.get("size") or 0)}, None
        if kind == "symlink":
            return {"kind": "symlink", "hash": None}, None
        if "bodyStore" in entry:
            raw = entry["bodyStore"].read(entry)
            if raw is not None:
                return raw, None
        # A live file is a valid fallback only if it is still the captured version.
        raw_disk, _mt, _mns, _dg, _sz, err, _br = _inspect_file_content(root / rel, retain_bytes=True)
        if err is not None:
            return None, err
        if not _dg or _dg != entry.get("hash") or _sz != entry.get("size"):
            return None, "after_snapshot_changed"
        return raw_disk, None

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
            if _entry_is_unreadable(b_entry) or _entry_is_unreadable(a_entry):
                _add_issue("file_read_failed", rel, str((a_entry or b_entry or {}).get("error") or "read_failed"))
                continue
            b_raw = b_entry["bytes"] if b_entry is not None else _git_blob(head_before, rel)
            if a_entry is not None:
                a_raw = a_entry["bytes"]
                eff_a_entry = a_entry
            else:
                a_raw, a_mtime, _a_mns, _a_dg, _a_sz, a_err, _a_br = _inspect_file_content(root / rel, retain_bytes=True)
                if a_err is not None:
                    _add_issue("file_read_failed", rel, a_err)
                    continue
                eff_a_entry = {"mtime": a_mtime} if a_mtime is not None else None
            if _is_modot_ephemeral_agy_mcp(root, rel, b_raw=b_raw, a_raw=a_raw):
                continue
            if _raw_versions_equal(b_raw, a_raw):
                continue
            _record_entry(rel, b_raw, a_raw, eff_a_entry)
    elif mode == "fs":
        before_map = before.get("files") or {}
        after_map = after.get("files") or {}
        def _uncovered(snapshot):
            denied = {os.path.normcase(os.path.normpath(d)) for d in snapshot.get("unreadableDirs") or ()}
            def matches(rel):
                if not denied:
                    return False
                path = os.path.normcase(os.path.normpath(rel))
                while path:
                    if path in denied:
                        return True
                    parent = os.path.dirname(path)
                    if parent == path:
                        break
                    path = parent
                return "." in denied
            return matches

        before_denied, after_denied = _uncovered(before), _uncovered(after)
        before_truncated = bool(before.get("truncated"))
        after_truncated = bool(after.get("truncated"))
        for rel in sorted(set(before_map.keys()) | set(after_map.keys())):
            b_entry = before_map.get(rel)
            a_entry = after_map.get(rel)
            if _entry_is_unreadable(b_entry) or _entry_is_unreadable(a_entry):
                err_msg = str((a_entry or b_entry or {}).get("error") or "read_failed")
                code_err = "digest_read_failed" if "digest_read_failed" in err_msg else "file_read_failed"
                _add_issue(code_err, rel, err_msg)
                continue
            # Never fabricate confirmed deletions or additions when snapshot coverage was truncated
            if b_entry is not None and a_entry is None and (after_truncated or after_denied(rel)):
                _add_issue("uncovered_after_snapshot", rel, "path outside scanned coverage of after snapshot")
                continue
            if b_entry is None and a_entry is not None and (before_truncated or before_denied(rel)):
                _add_issue("uncovered_before_snapshot", rel, "path outside scanned coverage of before snapshot")
                continue

            if b_entry is not None and a_entry is not None:
                b_hash = b_entry.get("hash")
                a_hash = a_entry.get("hash")
                b_kind = b_entry.get("kind")
                a_kind = a_entry.get("kind")
                if b_kind == a_kind and b_hash is not None and a_hash is not None and b_hash == a_hash:
                    if b_kind != "large" or b_entry.get("size") == a_entry.get("size"):
                        continue

            b_raw = _materialize_before_raw(b_entry)
            if isinstance(b_raw, dict) and b_raw.get("kind") == "unloaded":
                _add_issue("before_content_unavailable", rel, "cannot verify line counts")
            a_raw, a_err = _materialize_after_raw(rel, a_entry)
            if a_err is not None:
                _add_issue("file_read_failed", rel, a_err)
                continue
            if _is_modot_ephemeral_agy_mcp(root, rel, b_raw=b_raw, a_raw=a_raw):
                continue
            if _raw_versions_equal(b_raw, a_raw):
                continue
            _record_entry(rel, b_raw, a_raw, a_entry)

    all_summary_files = genuine_summary_files + imported_summary_files
    # Separate UI preview (`files[:80]`) from complete persistence input (`changes`, no 120-file truncation!)
    full_changes = genuine_changes + imported_changes
    genuine_count = len(genuine_summary_files)
    imported_count = len(imported_summary_files)
    imported_paths = [f["path"] for f in imported_summary_files]

    if added_total or deleted_total or genuine_count:
        summary_text = f"+{added_total} -{deleted_total}"
    elif imported_count:
        summary_text = f"引入 {imported_count} 个文件"
    elif scan_incomplete:
        summary_text = "扫描不完整（部分文件未核实）"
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
    b_stats = before.get("scanStats") if isinstance(before.get("scanStats"), dict) else {}
    a_stats = after.get("scanStats") if isinstance(after.get("scanStats"), dict) else {}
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
        "filesPreviewTruncated": len(all_summary_files) > 80,
        "changes": full_changes,
        "statText": "\n".join(stat_lines)[:4000],
        "patch": full_patch[:max_patch_chars],
        "patchTruncated": patch_truncated,
        "incomplete": scan_incomplete,
        "unverifiedPaths": sorted(unverified_paths),
        "scanIssues": scan_issues,
        "scanStats": {
            "beforeFiles": int(b_stats.get("totalFiles") or len(before.get("files") or {})),
            "afterFiles": int(a_stats.get("totalFiles") or len(after.get("files") or {})),
            "bytesRead": int(b_stats.get("bytesRead") or 0) + int(a_stats.get("bytesRead") or 0),
            "beforeContentCachedBytes": int(b_stats.get("contentCachedBytes") or 0),
            "afterContentCachedBytes": int(a_stats.get("contentCachedBytes") or 0),
            "beforeElapsedMs": float(b_stats.get("elapsedMs") or 0.0),
            "afterElapsedMs": float(a_stats.get("elapsedMs") or 0.0),
        },
    }


_EPHEMERAL_MCP_PATHS = frozenset({
    ".agents/mcp_config.json",
    ".mcp.json",
    ".cursor/mcp.json",
    ".gemini/settings.json",
    ".qwen/settings.json",
    ".qoder/mcp.json",
})


_EPHEMERAL_UNSET = object()


def _is_modot_ephemeral_agy_mcp(
    root: Path,
    rel: str,
    *,
    b_raw: bytes | dict[str, Any] | None | object = _EPHEMERAL_UNSET,
    a_raw: bytes | dict[str, Any] | None | object = _EPHEMERAL_UNSET,
) -> bool:
    """识别并过滤仅包含 Modot 临时工作区 MCP/推理覆盖字段的变化，同时确保用户真实编辑保持可见。"""
    norm_rel = str(rel or "").replace("\\", "/").strip().lower()
    if norm_rel not in _EPHEMERAL_MCP_PATHS:
        return False
    warm_pool_owned = False
    if norm_rel == ".agents/mcp_config.json":
        try:
            from .. import agy_warm_pool as _awp_chk
            warm_pool_owned = bool(_awp_chk.POOL.owns_mcp_config(root))
        except Exception:
            warm_pool_owned = False

    def _load_head_blob() -> bytes | None:
        git_bin = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not git_bin or not (root / ".git").exists():
            return None
        rc_c, raw_c = _git_run_bytes(git_bin, root, "show", f"HEAD:{norm_rel}")
        return raw_c if rc_c == 0 else None

    try:
        from . import agy as _agy_mod

        kwargs: dict[str, Any] = {
            "head_loader": _load_head_blob,
            "warm_pool_owned": warm_pool_owned,
        }
        if b_raw is not _EPHEMERAL_UNSET:
            kwargs["b_raw"] = b_raw
        if a_raw is not _EPHEMERAL_UNSET:
            kwargs["a_raw"] = a_raw
        return bool(_agy_mod.is_ephemeral_only_mcp_diff(root, norm_rel, **kwargs))
    except Exception:
        return False


def collect_worktree_diff(
    cwd: str | Path,
    *,
    max_patch_chars: int = 8000,
    include_untracked: bool = True,
    turn_started_at: float | None = None,
    written_paths: Iterable[str] | None = None,
    imported_paths: Iterable[str] | None = None,
    imported_baselines: Mapping[str, Any] | None = None,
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

    ci = _is_case_insensitive_root(root)
    written_lookup = _build_path_lookup(root, written_paths, case_insensitive=ci)
    imported_lookup = _build_path_lookup(root, imported_paths, case_insensitive=ci)
    baseline_lookup = _build_imported_baselines_lookup(root, imported_baselines, case_insensitive=ci)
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
        rel_key = _path_lookup_key(rel, case_insensitive=ci)
        if f["status"] == "untracked":
            imp_base = baseline_lookup.get(rel_key)
            if imp_base is not None:
                cur_raw, _mt, _mns, _dg, _sz, cur_err, _br = _inspect_file_content(root / rel, retain_bytes=True)
                if cur_err is None and cur_raw is not None:
                    if _raw_versions_equal(imp_base, cur_raw):
                        imported_files.append({
                            "path": rel,
                            "status": "imported",
                            "attribution": "imported_existing_file",
                            "imported": True,
                            "added": 0,
                            "deleted": 0,
                        })
                        continue
                    add_n, del_n, _p = _line_diff_stats(imp_base, cur_raw, rel)
                    f["added"] = add_n
                    f["deleted"] = del_n
                    f["attribution"] = "imported_then_edited"
                    added_total += add_n
                    deleted_total += del_n
                    untracked.append(rel)
                    genuine_files.append(f)
                    continue
            is_imp = (
                (rel_key in imported_lookup and rel_key not in written_lookup)
                or _is_imported_new_file(
                    root,
                    rel,
                    None,
                    cutoff_ts=cutoff_ts,
                    written_lookup=written_lookup,
                    case_insensitive=ci,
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
        if _path_lookup_key(p_key, case_insensitive=ci) in imported_lookup and _path_lookup_key(p_key, case_insensitive=ci) not in written_lookup and d_n == 0:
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
