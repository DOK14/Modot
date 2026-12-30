"""Immutable observed source versions, independent of Git HEAD and live files.

This store grants no execution or write capability. A prepared record is saved
before an effect; missing final observation remains unknown, never replayed.
"""
# 主要引用方包括 `workbench.py` 和 `code_service.py`。
from contextlib import contextmanager
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time
import threading
from . import workbench as W, projects, observability
from .filelock import FileLock

MAX_FILES = 10000
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_OBJECT_BYTES = 512 * 1024 * 1024
MAX_METADATA_BYTES = 256 * 1024 * 1024
MAX_SNAPSHOT_BYTES = 4 * 1024 * 1024
IMPORTED_MTIME_GRACE_SEC = 2.0
CLI_CHANGE_CHUNK_SIZE = 100
_VOLUME_CASE_CACHE = {}


def _path_is_case_insensitive(resource_path=None):
    """Return whether `resource_path` resides on a case-insensitive filesystem (Windows/macOS APFS probe)."""
    if os.name == "nt":
        return True
    if sys.platform != "darwin":
        return False
    if not resource_path:
        return True
    try:
        resolved = Path(resource_path).resolve()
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


def _is_imported_entry(item):
    return isinstance(item, dict) and (
        item.get("status") == "imported"
        or item.get("attribution") == "imported_existing_file"
        or bool(item.get("imported"))
    )


def _path_mtime(root, rel):
    try:
        fp = Path(root) / rel
        st = fp.lstat() if fp.is_symlink() else fp.stat()
        return float(st.st_mtime)
    except OSError:
        return None


def _clean_rel_path(raw):
    norm = str(raw or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _imported_path_key(rel, *, case_insensitive=None):
    norm = _clean_rel_path(rel)
    ci = (os.name == "nt") if case_insensitive is None else bool(case_insensitive)
    return norm.casefold() if ci else norm


def _canonical_resource_key(resource_path):
    if not resource_path:
        return ""
    try:
        resolved = str(Path(resource_path).resolve())
    except OSError:
        resolved = str(resource_path)
    return resolved.casefold() if _path_is_case_insensitive(resource_path) else resolved


def _resolve_conversation_run_dir(ident):
    if not ident:
        return None
    base = W.P.data_root()
    for cand in (base / "runs" / ident, base / ident):
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return None


def _normalize_rewind_applied_entries(applied_file_changes):
    """Flatten turn_rewind appliedFileChanges into normalized (resourcePath, path, action, ...) records."""
    out = []
    for item in applied_file_changes or ():
        if not isinstance(item, dict):
            continue
        if "entries" in item and item.get("root"):
            root_str = str(item["root"])
            for entry in item.get("entries") or ():
                if not isinstance(entry, dict) or not entry.get("rel"):
                    continue
                rel = _clean_rel_path(entry["rel"])
                if not rel:
                    continue
                out.append({
                    "resourcePath": root_str,
                    "path": rel,
                    "action": str(entry.get("action") or ""),
                    "preRollbackSha256": entry.get("afterSha256") or entry.get("afterBlob"),
                    "postRewindState": entry.get("postRewindState"),
                })
        elif item.get("resourcePath") and item.get("path"):
            rel = _clean_rel_path(item["path"])
            if rel:
                out.append({
                    "resourcePath": str(item["resourcePath"]),
                    "path": rel,
                    "action": str(item.get("action") or ""),
                    "preRollbackSha256": item.get("preRollbackSha256"),
                    "postRewindState": item.get("postRewindState"),
                })
    return out


def record_rewind_effect(
    ident,
    rewind_id,
    run_id,
    *,
    restore_files=True,
    file_rollback_status="rolled_back",
    applied_file_changes=(),
    skipped_file_changes=(),
    max_seq_at_rewind=None,
    created_at=None,
    db=None,
):
    """Persist durable rewind-to-change-history linkage without deleting or mutating historical `changes` rows."""
    if not ident or not rewind_id:
        return None
    applied_paths = _normalize_rewind_applied_entries(applied_file_changes)
    now = float(created_at) if isinstance(created_at, (int, float)) else time.time()

    def _apply(conn):
        seq_mark = max_seq_at_rewind
        if seq_mark is None:
            row_m = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM changes WHERE thread=?", (ident,)).fetchone()
            seq_mark = int(row_m[0] or 0) if row_m else 0
        payload = {
            "rewindId": str(rewind_id),
            "conversationId": str(ident),
            "runId": str(run_id or ""),
            "restoreFiles": bool(restore_files),
            "status": "active",
            "fileRollbackStatus": str(file_rollback_status or ""),
            "appliedPaths": applied_paths,
            "remainingAppliedPaths": list(applied_paths),
            "skippedPaths": list(skipped_file_changes or ()),
            "maxSeqAtRewind": int(seq_mark),
            "createdAt": now,
            "updatedAt": now,
        }
        conn.execute(
            """INSERT OR REPLACE INTO rewind_effects
               (rewind_id, thread, run_id, status, restore_files, data, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                str(rewind_id),
                str(ident),
                str(run_id or ""),
                "active",
                1 if restore_files else 0,
                json.dumps(payload, ensure_ascii=False),
                now,
                now,
            ),
        )
        return payload

    if db is not None:
        return _apply(db)
    with FileLock(W.home() / "change-store.lock"), database() as conn:
        return _apply(conn)


def mark_rewind_undone(ident, rewind_id, *, failed_paths=(), undone_at=None, db=None):
    """Mark a previously recorded rewind as undone (only called AFTER undo succeeds on disk)."""
    if not ident or not rewind_id:
        return None
    now = float(undone_at) if isinstance(undone_at, (int, float)) else time.time()

    failed_keys = set()
    for fp in failed_paths or ():
        if isinstance(fp, dict) and fp.get("root") and fp.get("rel"):
            rk = _canonical_resource_key(fp["root"])
            pk = _imported_path_key(fp["rel"], case_insensitive=_path_is_case_insensitive(fp["root"]))
            failed_keys.add((rk, pk))
        elif isinstance(fp, (tuple, list)) and len(fp) >= 2:
            rk = _canonical_resource_key(fp[0])
            pk = _imported_path_key(fp[1], case_insensitive=_path_is_case_insensitive(fp[0]))
            failed_keys.add((rk, pk))

    def _apply(conn):
        found = conn.execute(
            "SELECT data FROM rewind_effects WHERE rewind_id=? AND thread=?",
            (str(rewind_id), str(ident)),
        ).fetchone()
        if not found:
            rebuild_rewind_effects(ident, db=conn)
            found = conn.execute(
                "SELECT data FROM rewind_effects WHERE rewind_id=? AND thread=?",
                (str(rewind_id), str(ident)),
            ).fetchone()
        if not found:
            return None
        try:
            payload = json.loads(found[0])
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None

        if not failed_keys:
            new_status = "undone"
            payload["remainingAppliedPaths"] = []
        else:
            remaining = []
            for entry in payload.get("appliedPaths") or ():
                if not isinstance(entry, dict):
                    continue
                rk = _canonical_resource_key(entry.get("resourcePath"))
                pk = _imported_path_key(
                    entry.get("path"),
                    case_insensitive=_path_is_case_insensitive(entry.get("resourcePath")),
                )
                if (rk, pk) in failed_keys:
                    remaining.append(entry)
            payload["remainingAppliedPaths"] = remaining
            new_status = "partial_undo" if remaining else "undone"

        payload["status"] = new_status
        payload["undoneAt"] = now
        payload["updatedAt"] = now
        conn.execute(
            "UPDATE rewind_effects SET status=?, data=?, updated_at=? WHERE rewind_id=? AND thread=?",
            (new_status, json.dumps(payload, ensure_ascii=False), now, str(rewind_id), str(ident)),
        )
        return payload

    if db is not None:
        return _apply(db)
    with FileLock(W.home() / "change-store.lock"), database() as conn:
        return _apply(conn)


def rebuild_rewind_effects(ident, run_dir=None, *, db=None):
    """Rebuild derived `rewind_effects` index rows from durable on-disk rewind journal & backup manifests."""
    if not ident:
        return 0
    rdir = Path(run_dir) if run_dir is not None else _resolve_conversation_run_dir(ident)
    if rdir is None or not rdir.is_dir():
        return 0

    records_by_id = {}
    journal_path = rdir / "rewind-history.json"
    if journal_path.is_file():
        try:
            raw_j = json.loads(journal_path.read_text(encoding="utf-8"))
            items = raw_j.get("rewinds") if isinstance(raw_j, dict) else (raw_j if isinstance(raw_j, list) else [])
            for rec in items:
                if isinstance(rec, dict) and rec.get("rewindId"):
                    records_by_id[str(rec["rewindId"])] = dict(rec)
        except (OSError, ValueError):
            pass

    bk_dir = rdir / "rewind-backups"
    if bk_dir.is_dir():
        for mf in sorted(bk_dir.glob("*/manifest.json")):
            try:
                m = json.loads(mf.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(m, dict) or not m.get("rewindId"):
                continue
            if str(m.get("status") or "committed") != "committed":
                continue
            rid = str(m["rewindId"])
            if rid in records_by_id:
                # Merge undone state from manifest if newer
                if m.get("undone") is True and records_by_id[rid].get("status") == "active":
                    records_by_id[rid]["undone"] = True
                    records_by_id[rid]["undoPartial"] = bool(m.get("undoPartial"))
                    records_by_id[rid]["undoConflicts"] = list(m.get("undoConflicts") or ())
                    records_by_id[rid]["undoneAt"] = m.get("undoneAt")
                continue
            applied_raw = m.get("appliedFileChanges") if "appliedFileChanges" in m else m.get("fileChanges")
            records_by_id[rid] = {
                "rewindId": rid,
                "conversationId": str(m.get("conversationId") or ident),
                "runId": str(m.get("rewoundRunId") or ""),
                "restoreFiles": bool(m.get("restoreFiles", bool(applied_raw))),
                "fileRollbackStatus": str(m.get("fileRollbackStatus") or ""),
                "appliedFileChanges": applied_raw or [],
                "skippedFileChanges": m.get("skippedFileChanges") or [],
                "maxSeqAtRewind": m.get("maxSeqAtRewind"),
                "createdAt": float(m.get("createdAt") or 0),
                "undone": bool(m.get("undone")),
                "undoPartial": bool(m.get("undoPartial")),
                "undoConflicts": list(m.get("undoConflicts") or ()),
                "undoneAt": m.get("undoneAt"),
            }

    if not records_by_id:
        return 0

    def _apply(conn):
        count = 0
        for rid, rec in sorted(records_by_id.items(), key=lambda kv: float(kv[1].get("createdAt") or 0.0)):
            applied_src = rec.get("appliedPaths") if "appliedPaths" in rec else rec.get("appliedFileChanges")
            applied_paths = _normalize_rewind_applied_entries(applied_src)
            restore_files = bool(rec.get("restoreFiles", bool(applied_paths)))
            max_seq = rec.get("maxSeqAtRewind")
            if max_seq is None:
                # Derive deterministic seq watermark from historical rows up to this rewound run
                run_ref = str(rec.get("runId") or "")
                if run_ref:
                    row_s = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM changes WHERE thread=? AND json_extract(data,'$.source.runId')=?",
                        (ident, run_ref),
                    ).fetchone()
                    max_seq = int(row_s[0] or 0) if row_s else 0
                # A missing legacy watermark may only use observations that
                # predate this rewind. Never extend it to subsequent turns.
                if not max_seq:
                    max_seq = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) FROM changes WHERE thread=? AND json_extract(data,'$.finished') <= ?",
                        (ident, float(rec.get("createdAt") or 0)),
                    ).fetchone()[0]

            is_undone = bool(rec.get("undone") or rec.get("status") == "undone")
            is_partial_undo = bool(rec.get("undoPartial") or rec.get("status") == "partial_undo")
            if is_undone and not is_partial_undo:
                eff_status = "undone"
                remaining_paths = []
            elif is_partial_undo:
                if isinstance(rec.get("remainingAppliedPaths"), list):
                    remaining_paths = _normalize_rewind_applied_entries(rec["remainingAppliedPaths"])
                else:
                    conflict_rels = {
                        _clean_rel_path(c.get("rel"))
                        for c in (rec.get("undoConflicts") or ())
                        if isinstance(c, dict) and c.get("rel")
                    }
                    remaining_paths = [p for p in applied_paths if p["path"] in conflict_rels]
                eff_status = "partial_undo" if remaining_paths else "undone"
            else:
                eff_status = "active"
                remaining_paths = list(applied_paths)

            created_ts = float(rec.get("createdAt") or time.time())
            updated_ts = float(rec.get("undoneAt") or rec.get("updatedAt") or created_ts)
            payload = {
                "rewindId": rid,
                "conversationId": str(ident),
                "runId": str(rec.get("runId") or ""),
                "restoreFiles": restore_files,
                "status": eff_status,
                "fileRollbackStatus": str(rec.get("fileRollbackStatus") or ""),
                "appliedPaths": applied_paths,
                "remainingAppliedPaths": remaining_paths,
                "skippedPaths": list(rec.get("skippedPaths") or rec.get("skippedFileChanges") or ()),
                "maxSeqAtRewind": int(max_seq),
                "createdAt": created_ts,
                "updatedAt": updated_ts,
            }
            if rec.get("undoneAt"):
                payload["undoneAt"] = rec["undoneAt"]
            conn.execute(
                """INSERT OR REPLACE INTO rewind_effects
                   (rewind_id, thread, run_id, status, restore_files, data, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    rid,
                    str(ident),
                    str(rec.get("runId") or ""),
                    eff_status,
                    1 if restore_files else 0,
                    json.dumps(payload, ensure_ascii=False),
                    created_ts,
                    updated_ts,
                ),
            )
            count += 1
        return count

    if db is not None:
        return _apply(db)
    with FileLock(W.home() / "change-store.lock"), database() as conn:
        return _apply(conn)


def _load_active_rewind_effects(db, ident):
    rows = db.execute(
        "SELECT rewind_id, run_id, status, restore_files, data FROM rewind_effects WHERE thread=? ORDER BY created_at ASC",
        (ident,),
    ).fetchall()
    if not rows:
        rdir = _resolve_conversation_run_dir(ident)
        if rdir is not None and (
            (rdir / "rewind-history.json").is_file() or (rdir / "rewind-backups").is_dir()
        ):
            try:
                if rebuild_rewind_effects(ident, rdir, db=db) > 0:
                    rows = db.execute(
                        "SELECT rewind_id, run_id, status, restore_files, data FROM rewind_effects WHERE thread=? ORDER BY created_at ASC",
                        (ident,),
                    ).fetchall()
            except (sqlite3.Error, OSError, ValueError):
                pass
    active = []
    for rewind_id, run_id, status, restore_files, raw in rows:
        if status not in {"active", "partial_undo"} or not restore_files:
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if isinstance(payload, dict):
            active.append(payload)
    return active


def _build_rewind_exclusion_index(active_rewinds):
    """Build lookup maps of actively rolled-back `(runId, resourceKey, pathKey)` and `removed` seq watermarks."""
    by_run_res_path = {}
    removed_watermark = {}
    for rw in active_rewinds or ():
        run_id = str(rw.get("runId") or "").strip()
        max_seq = int(rw.get("maxSeqAtRewind") or 0)
        entries = rw.get("remainingAppliedPaths")
        if entries is None:
            entries = rw.get("appliedPaths") or ()
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            rp = entry.get("resourcePath")
            rk = _canonical_resource_key(rp)
            if not rk:
                continue
            ci = _path_is_case_insensitive(rp)
            pk = _imported_path_key(entry["path"], case_insensitive=ci)
            if not pk:
                continue
            if run_id:
                key3 = (run_id, rk, pk)
                by_run_res_path[key3] = max(by_run_res_path.get(key3, 0), max_seq)
            if entry.get("action") == "removed":
                key2 = (rk, pk)
                removed_watermark[key2] = max(removed_watermark.get(key2, 0), max_seq)
    return by_run_res_path, removed_watermark


def active_rewound_effects_for_resource(ident, resource_path, *, db=None):
    """Return `(by_run_path, removed_watermark, signature)` for active rewinds affecting `(ident, resource_path)`."""
    if not ident or not resource_path:
        return {}, {}, []
    if db is None and not (W.home() / "change-history.sqlite3").is_file():
        return {}, {}, []
    target_rk = _canonical_resource_key(resource_path)
    if not target_rk:
        return {}, {}, []
    ci = _path_is_case_insensitive(resource_path)
    try:
        if db is not None:
            active_rewinds = _load_active_rewind_effects(db, ident)
        else:
            with database() as conn:
                active_rewinds = _load_active_rewind_effects(conn, ident)
    except (W.Problem, sqlite3.Error, OSError):
        return {}, {}, []

    by_run_path = {}
    removed_watermark = {}
    sig_items = []
    for rw in active_rewinds:
        run_id = str(rw.get("runId") or "").strip()
        max_seq = int(rw.get("maxSeqAtRewind") or 0)
        entries = rw.get("remainingAppliedPaths")
        if entries is None:
            entries = rw.get("appliedPaths") or ()
        matched_paths = []
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("path"):
                continue
            if _canonical_resource_key(entry.get("resourcePath")) != target_rk:
                continue
            pk = _imported_path_key(entry["path"], case_insensitive=ci)
            if not pk:
                continue
            matched_paths.append((pk, str(entry.get("action") or "")))
            if run_id:
                key2 = (run_id, pk)
                by_run_path[key2] = max(by_run_path.get(key2, 0), max_seq)
            if entry.get("action") == "removed":
                removed_watermark[pk] = max(removed_watermark.get(pk, 0), max_seq)
        if matched_paths:
            sig_items.append({
                "rewindId": str(rw.get("rewindId") or ""),
                "runId": run_id,
                "status": str(rw.get("status") or ""),
                "maxSeq": max_seq,
                "paths": sorted(matched_paths),
            })
    return by_run_path, removed_watermark, sig_items


def _disk_file_matches_imported_version(resource_path, rel, after_meta):
    """When a tracked imported path exists on disk, verify its content version still matches the recorded import."""
    if not resource_path or not rel or not isinstance(after_meta, dict):
        return True
    root = Path(resource_path)
    try:
        if not root.is_dir():
            return True
        fp = root / rel
        if fp.is_symlink():
            return after_meta.get("kind") == "symlink"
        if not fp.exists():
            return True
        if not fp.is_file():
            return False
        exp_kind = str(after_meta.get("kind") or "")
        if exp_kind == "symlink":
            return False
        exp_hash = after_meta.get("hash")
        exp_bytes = after_meta.get("bytes")
        st = fp.stat()
        if exp_bytes is not None and int(st.st_size) != int(exp_bytes):
            return False
        if exp_hash and exp_kind in {"text", "binary", "large"}:
            hasher = hashlib.sha256()
            with fp.open("rb") as stream:
                while True:
                    chunk = stream.read(1024 * 1024)
                    if not chunk:
                        break
                    hasher.update(chunk)
            return hasher.hexdigest() == exp_hash
    except OSError:
        return True
    return True


def imported_paths_for_conversation(ident, resource_path=None, *, db=None):
    """Return active relative paths currently tracked as untouched imported existing files for this conversation.

    Excludes paths whose turn was rolled back by an active rewind (while preserving immutable historical `changes` rows)
    and verifies on-disk content version when the path exists under `resource_path`.
    """
    if not ident:
        return set()
    if db is None and not (W.home() / "change-history.sqlite3").is_file():
        return set()
    target_key = _canonical_resource_key(resource_path) if resource_path else None
    imported = {}
    try:
        if db is not None:
            rows = db.execute("SELECT seq, data FROM changes WHERE thread=? ORDER BY seq ASC", (ident,)).fetchall()
            active_rewinds = _load_active_rewind_effects(db, ident)
        else:
            with database() as conn:
                rows = conn.execute("SELECT seq, data FROM changes WHERE thread=? ORDER BY seq ASC", (ident,)).fetchall()
                active_rewinds = _load_active_rewind_effects(conn, ident)
    except (W.Problem, sqlite3.Error, OSError):
        return set()

    by_run_res_path, removed_watermark = _build_rewind_exclusion_index(active_rewinds)

    for seq, raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        rp = row.get("resourcePath")
        rp_key = _canonical_resource_key(rp) if rp else ""
        if target_key is not None:
            if not rp_key or rp_key != target_key:
                continue
        ci = _path_is_case_insensitive(rp or resource_path)
        row_run_id = str((row.get("source") or {}).get("runId") or "").strip()
        for item in row.get("files") or ():
            if not isinstance(item, dict) or not item.get("path"):
                continue
            p = str(item["path"])
            k = _imported_path_key(p, case_insensitive=ci)
            if not k:
                continue
            # Exclude file changes whose turn was rolled back by an active rewind (without mutating historical rows)
            if row_run_id and rp_key:
                rw_seq = by_run_res_path.get((row_run_id, rp_key, k))
                if rw_seq is not None and int(seq) <= rw_seq:
                    continue
            if _is_imported_entry(item):
                if rp_key:
                    rem_seq = removed_watermark.get((rp_key, k))
                    if rem_seq is not None and int(seq) <= rem_seq:
                        imported.pop((rp_key, k), None)
                        continue
                imported[(rp_key, k)] = (p, item.get("after"), rp)
            else:
                imported.pop((rp_key, k), None)

    out = set()
    for (_rp_key, _k), (p, after_meta, row_rp) in imported.items():
        check_root = resource_path or row_rp
        if check_root and not _disk_file_matches_imported_version(check_root, p, after_meta):
            continue
        out.add(p)
    return out


def _attribution_path_key(rel, *, case_insensitive=None):
    norm = str(rel or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    ci = (os.name == "nt" or sys.platform == "darwin") if case_insensitive is None else bool(case_insensitive)
    return norm.casefold() if ci else norm


def turn_attribution_summary(ident, run_id, resource_path, *, since_ts=None, db=None):
    """Read-only per-checkout attribution summary for a turn and concurrent edits by other threads."""
    empty = {
        "hasOwnRecords": False,
        "hasUnknownOwnRecord": False,
        "verifiedPaths": {},
        "observedPaths": {},
        "importedPaths": set(),
        "otherThreadsOnRoot": set(),
        "otherThreadTouches": {},
        "ownMaxSeq": 0,
    }
    if not ident or not resource_path:
        return empty
    if db is None and not (W.home() / "change-history.sqlite3").is_file():
        return empty

    target_key = _canonical_resource_key(resource_path)
    if not target_key:
        return empty

    rid = str(run_id or "").strip()
    try:
        if db is not None:
            rows = db.execute("SELECT seq, thread, data FROM changes ORDER BY seq ASC").fetchall()
        else:
            with database() as conn:
                rows = conn.execute("SELECT seq, thread, data FROM changes ORDER BY seq ASC").fetchall()
    except (W.Problem, sqlite3.Error, OSError):
        return empty

    own_rows = []
    other_rows = []
    other_threads_on_root = set()
    own_max_seq = 0
    has_own_records = False
    has_unknown_own_record = False

    for seq, row_thread, raw in rows:
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if _canonical_resource_key(row.get("resourcePath")) != target_key:
            continue
        if row_thread == ident:
            row_rid = str((row.get("source") or {}).get("runId") or "").strip()
            if rid and row_rid == rid:
                has_own_records = True
                if seq > own_max_seq:
                    own_max_seq = seq
                own_rows.append((seq, row))
        else:
            other_threads_on_root.add(str(row_thread))
            other_rows.append((seq, str(row_thread), row))

    verified_paths = {}
    observed_paths = {}
    imported_paths = set()

    case_insensitive = _path_is_case_insensitive(resource_path)
    for seq, row in own_rows:
        state = str(row.get("state") or "")
        if state == "unknown":
            has_unknown_own_record = True
        if state not in {"observed", "unknown"}:
            continue
        # P1-07: Never treat an incomplete/unverified workspace scan as P0 rewind ownership proof.
        if row.get("scanIncomplete"):
            has_unknown_own_record = True
            continue
        for item in row.get("files") or ():
            if not isinstance(item, dict) or not item.get("path"):
                continue
            rel = str(item["path"])
            k = _attribution_path_key(rel, case_insensitive=case_insensitive)
            if not k:
                continue
            if _is_imported_entry(item):
                # A completed tool event can confirm ownership, but even then the
                # recorded import version must match the file about to be changed.
                imported_paths.add(k)
            entry = {
                "path": rel,
                "before": item.get("before"),
                "after": item.get("after"),
                "status": item.get("status"),
                "attribution": item.get("attribution"),
                "seq": seq,
                "operation": row.get("operation"),
                "finished": row.get("finished"),
            }
            if item.get("attribution") == "verified_file_write":
                # Only rewind an uninterrupted chain of writes. If a second writer
                # intervened, the next receipt starts a new chain at that version.
                prev = verified_paths.get(k)
                prior = entry.get("before") or {}
                if prev and (
                    (prior.get("hash") and prior["hash"] == (prev.get("after") or {}).get("hash"))
                    or prior.get("kind") == (prev.get("after") or {}).get("kind") == "absent"
                ):
                    entry["before"] = prev["before"]
                    entry["firstSeq"] = prev.get("firstSeq", prev["seq"])
                verified_paths[k] = entry
                imported_paths.discard(k)
            else:
                observed_paths[k] = entry

    other_thread_touches = {}
    for seq, row_thread, row in other_rows:
        state = str(row.get("state") or "")
        if state not in {"observed", "unknown"}:
            continue
        row_ts = row.get("finished") if isinstance(row.get("finished"), (int, float)) else row.get("started")
        is_relevant = (
            (own_max_seq > 0 and seq > own_max_seq)
            or (since_ts is not None and isinstance(row_ts, (int, float)) and float(row_ts) >= float(since_ts) - 1.0)
            or (since_ts is None and own_max_seq == 0)
        )
        if not is_relevant:
            continue
        for item in row.get("files") or ():
            if not isinstance(item, dict) or not item.get("path"):
                continue
            if _is_imported_entry(item):
                continue
            k = _attribution_path_key(item["path"], case_insensitive=case_insensitive)
            if not k:
                continue
            other_thread_touches.setdefault(k, []).append({
                "thread": row_thread,
                "seq": seq,
                "started": row.get("started"),
                "finished": row.get("finished"),
                "status": item.get("status"),
                "attribution": item.get("attribution"),
                "after": item.get("after"),
            })

    return {
        "hasOwnRecords": has_own_records,
        "hasUnknownOwnRecord": has_unknown_own_record,
        "verifiedPaths": verified_paths,
        "observedPaths": observed_paths,
        "importedPaths": imported_paths,
        "otherThreadsOnRoot": other_threads_on_root,
        "otherThreadTouches": other_thread_touches,
        "ownMaxSeq": own_max_seq,
    }


class SourceSnapshotCapacity(W.Problem):
    # A source scan exceeded its bound. The history store may still retain exact targets.
    def __init__(self, message):
        super().__init__("history_capacity", message, 409)


def metadata_capacity(db, reserve=0):
    size=db.execute('PRAGMA page_count').fetchone()[0]*db.execute('PRAGMA page_size').fetchone()[0]
    if size+reserve>MAX_METADATA_BYTES:
        raise W.Problem('history_capacity','修改历史元数据容量已满；保留已有历史，不自动删除',409)


@contextmanager
def database():
    db = None
    try:
        # First readers and recorder can race on a brand-new database. SQLite
        # cannot upgrade journal mode while another initializer holds a read
        # lock, even with busy_timeout. Serialize initialization across owners.
        with FileLock(W.home() / "change-schema.lock"):
            db = sqlite3.connect(W.home() / "change-history.sqlite3", timeout=10)
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("CREATE TABLE IF NOT EXISTS objects (hash TEXT PRIMARY KEY, bytes INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS snapshots (hash TEXT PRIMARY KEY, data TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS changes (seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, thread TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS changes_thread ON changes(thread,seq)")
            db.execute("CREATE TABLE IF NOT EXISTS baselines (thread TEXT, resource TEXT, snapshot TEXT NOT NULL, PRIMARY KEY(thread,resource))")
            db.execute("CREATE TABLE IF NOT EXISTS run_baselines (thread TEXT, resource TEXT, run TEXT, snapshot TEXT NOT NULL, PRIMARY KEY(thread,resource,run))")
            db.execute("CREATE TABLE IF NOT EXISTS observations (seq INTEGER PRIMARY KEY, change_id TEXT UNIQUE NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS ranges (id TEXT PRIMARY KEY, thread TEXT NOT NULL, data TEXT NOT NULL)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS rewind_effects (
                    rewind_id TEXT PRIMARY KEY,
                    thread TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    restore_files INTEGER NOT NULL,
                    data TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS rewind_effects_thread ON rewind_effects(thread, created_at)")
            db.execute(
                """CREATE TABLE IF NOT EXISTS cli_change_batches (
                    batch_key TEXT PRIMARY KEY,
                    thread TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    action_id TEXT NOT NULL,
                    total_chunks INTEGER NOT NULL,
                    completed_chunks TEXT NOT NULL,
                    expected_count INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    data TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS cli_change_batches_run ON cli_change_batches(thread, resource, run_id)")
            db.execute("""CREATE TABLE IF NOT EXISTS cli_pending_plans (
                plan_id TEXT PRIMARY KEY, batch_key TEXT NOT NULL, payload TEXT NOT NULL
            )""")
            from .project_activity import ensure_tables

            ensure_tables(db)
            db.commit()
        yield db
        db.commit()
    except sqlite3.OperationalError as error:
        if "locked" in str(error).lower() or "busy" in str(error).lower():
            raise W.Problem("history_busy", "代码历史正忙，请稍后重新读取；未重放原操作", 409) from error
        raise
    finally:
        if db is not None: db.close()


def version(value):
    return W.digest(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


def relative_name(ws,path):
    root=Path(ws['path']).resolve()
    lexical=Path(os.path.abspath(root/str(path)))
    try:return lexical.relative_to(root).as_posix()
    except ValueError:raise W.Problem('path_escape','历史源路径不在所选工作区内',403)


def object_path(digest, *, root=None):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise W.Problem("invalid_version", "源文件版本引用无效")
    root = (W.home() / "change-objects").resolve() if root is None else root
    return W.file_path_from_root(root, digest[:2] + "/" + digest[2:])


def put_object(db, raw, *, root=None):
    digest = W.digest(raw)
    path = object_path(digest, root=root)
    indexed = db.execute("SELECT 1 FROM objects WHERE hash=?", (digest,)).fetchone()
    if not indexed:
        size = db.execute("SELECT COALESCE(SUM(bytes),0) FROM objects").fetchone()[0]
        if size + len(raw) > MAX_OBJECT_BYTES:
            raise W.Problem("history_capacity", "修改历史保留容量已满；未开始新的写入", 409)
    if path.exists():
        if path.is_symlink() or path.stat().st_size != len(raw) or W.digest(path.read_bytes()) != digest:
            raise W.Problem("history_changed", "已保留的源文件版本发生变化", 409)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
    db.execute("INSERT OR IGNORE INTO objects VALUES(?,?)", (digest, len(raw)))
    return digest


def filesystem_sources(ws, *, check=None):
    """Bounded no-Git baseline; excluded dependency/output directories are explicit."""
    paths = set()
    for base, dirs, names in os.walk(ws["path"], followlinks=False):
        if check is not None:
            check()
        dirs[:] = [name for name in dirs if name not in W.IGNORE
                   and not (Path(base) / name).is_symlink()
                   and not getattr(Path(base) / name, "is_junction", lambda: False)()]
        for name in names:
            if name == ".git":
                continue
            paths.add((Path(base) / name).relative_to(ws["path"]).as_posix())
            if len(paths) > MAX_FILES:
                raise SourceSnapshotCapacity("源文件数量超过历史保留边界，未取得完整基线")
    return paths


def snapshot(db, ws, extra=(), explicit=False, *, check=None, reference=None, git_optional=False):
    if check is not None:
        check()
    git_source = not explicit and W.git_exe() and (Path(ws["path"]) / ".git").exists()
    head_before = None
    if git_source:
        try:
            head = W.safe_git(ws, ["rev-parse", "HEAD"], check=False)
            git_source = head.returncode == 0
            head_before = head.stdout.decode().strip() if git_source else None
        except (W.Problem, OSError):
            if not git_optional:
                raise
            git_source = False
    # Git-visible source and explicitly targeted ignored files. Generated and
    # ignored command outputs are outside this source snapshot, stated below.
    path_listing = W.safe_git(ws, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]).stdout if git_source else b''
    try:
        paths = set(path_listing.decode("utf8").split("\0")) - {""}
    except UnicodeDecodeError:
        raise W.Problem("history_encoding", "源文件路径不是 UTF-8，无法建立可核对历史", 409)
    if not explicit and not git_source:
        paths = filesystem_sources(ws, check=check)
    source_paths = set(paths)
    paths.update(relative_name(ws,p) for p in extra if isinstance(p, str) and p)
    if len(paths) > MAX_FILES:
        raise SourceSnapshotCapacity("源文件数量超过历史保留边界，未取得完整基线")
    index_modes={}
    if paths and git_source:
        index_args=['ls-files','--stage','-z']
        for entry in W.safe_git(ws,index_args).stdout.split(b'\0'):
            if not entry:continue
            fields,name=entry.split(b'\t',1)
            mode,_,stage=fields.split()
            if stage==b'0':index_modes[name.decode('utf8')]=mode.decode('ascii')
        if os.name=='nt':
            canonical={name.casefold():name for name in index_modes}
            paths={canonical.get(path.casefold(),path) for path in paths}
    elif os.name == 'nt' and reference:
        # Windows file writes preserve executable/index modes from the retained
        # baseline; they do not perform an index operation or infer a chmod.
        index_modes = {p: meta.get('mode', '100644') for p, meta in reference['files'].items()}
        canonical = {name.casefold(): name for name in index_modes}
        paths = {canonical.get(path.casefold(), path) for path in paths}
    files, total, observed_stats = {}, 0, {}
    from . import baseline
    workspace = Path(ws["path"])
    root = workspace.resolve()
    object_root = (W.home() / "change-objects").resolve()
    protected = baseline.read_snapshot_guard()
    objects = {}

    def stamp(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    for relative in sorted(paths):
        if check is not None:
            check()
        try:
            if index_modes.get(relative)=='120000':
                files[relative]=dict(kind='symlink',hash=None,mode='120000')
                continue
            lexical = root / relative
            path = W.file_path_from_root(root, relative)
            if protected(path):
                files[relative] = dict(kind="protected", hash=None)
                continue
            # Check original lexical path as well as resolved target.
            if lexical.is_symlink():
                files[relative] = dict(kind="symlink", hash=None)
                continue
            relative = path.relative_to(root).as_posix()
            try:
                initial_stat = path.stat()
            except (FileNotFoundError, NotADirectoryError):
                files[relative] = dict(kind="absent", hash=None)
                continue
            if not stat.S_ISREG(initial_stat.st_mode):
                files[relative] = dict(kind="unsupported", hash=None)
                continue
            size = initial_stat.st_size
            if size > W.LIMIT:
                files[relative] = dict(kind="large", hash=None, bytes=size)
                continue
            with path.open("rb") as stream:
                raw = stream.read(W.LIMIT + 1)
            info = path.stat()
            observed_stats[lexical.relative_to(root)] = (path, stamp(info))
            if len(raw) != info.st_size or stamp(initial_stat) != stamp(info):
                raise W.Problem("history_race", "读取历史版本时文件发生变化", 409)
            total += len(raw)
            if total > MAX_SOURCE_BYTES:
                raise SourceSnapshotCapacity(
                    f"本次源文件快照上限为 {MAX_SOURCE_BYTES / (1024 * 1024):g} MiB，"
                    f"已读取 {total} 字节，未取得完整基线"
                )
            kind = "text"
            try:
                if b"\0" in raw: raise UnicodeError()
                raw.decode("utf-8-sig")
            except UnicodeError:
                kind = "binary"
            digest = W.digest(raw)
            objects.setdefault(digest, raw)
            files[relative] = dict(kind=kind, hash=digest, bytes=len(raw),
                bom=raw.startswith(b'\xef\xbb\xbf'), eol="CRLF" if b'\r\n' in raw else "LF",
                mode=index_modes.get(relative,'100644') if os.name=='nt' else '100755' if info.st_mode&0o111 else '100644')
        except W.Problem as error:
            if error.code in {"path_escape", "protected_app_state", "protected_runtime"}:
                files[relative] = dict(kind="protected", hash=None)
            else:
                raise
    if check is not None:
        check()
    paths_after = W.safe_git(ws, ["ls-files", "--cached", "--others", "--exclude-standard", "-z"]).stdout if git_source else b''
    head_after = W.safe_git(ws, ["rev-parse", "HEAD"]).stdout.decode().strip() if git_source else None
    if paths_after != path_listing:
        raise W.Problem("history_race", "核对历史期间源文件集合发生变化", 409)
    if not explicit and not git_source and filesystem_sources(ws, check=check) != source_paths:
        raise W.Problem("history_race", "核对历史期间源文件集合发生变化", 409)
    for relative, (original, observed) in observed_stats.items():
        if check is not None:
            check()
        path = W.file_path_from_root(root, relative)
        try:
            current = stamp(path.stat())
        except (FileNotFoundError, NotADirectoryError):
            current = None
        if path != original or observed != current:
            raise W.Problem("history_race", "保存历史期间源文件发生变化", 409)
    if head_before != head_after or workspace.resolve() != root:
        raise W.Problem("history_race", "保存历史期间工作区发生变化，未将混合版本当作完整快照", 409)
    row = dict(version=1, files=files, workspaceRevision=version(dict(head=head_after,files=files)), head=head_after,
        coverage="explicit-targets" if explicit else "git-visible-source-and-explicit-targets" if git_source else "filesystem-source-excluding-dependency-and-output-directories",
        ignoredFilesIncluded=not explicit and not bool(git_source),
        unsupported=sum(f["kind"] not in {"text", "absent"} for f in files.values()))
    digest = store_snapshot(db, row)
    # Confirm the scan and its bounds before persisting any of its objects.
    for raw in objects.values():
        if check is not None:
            check()
        put_object(db, raw, root=object_root)
    return digest, row


def store_snapshot(db, row):
    encoded = json.dumps(row, ensure_ascii=False)
    if len(encoded.encode('utf8')) > MAX_SNAPSHOT_BYTES:
        raise SourceSnapshotCapacity('源版本清单超过保留边界，未取得完整基线')
    digest = version(row)
    db.execute("INSERT OR IGNORE INTO snapshots VALUES(?,?)", (digest, encoded))
    return digest


def load_snapshot(db, digest):
    found = db.execute("SELECT data FROM snapshots WHERE hash=?", (digest,)).fetchone()
    if not found: raise W.Problem("history_missing", "源文件历史快照已缺失", 410)
    value = json.loads(found[0])
    if version(value) != digest: raise W.Problem("history_changed", "源文件历史快照已变化", 409)
    return value


def retain_file_effect(db, before, images):
    old, new = images
    path, original = next(iter(before["files"].items()))
    if original["kind"] != ("absent" if old is None else "text") or original.get("hash") != (
        None if old is None else W.digest(old)
    ):
        raise W.Problem("revision_conflict", "保存前目标文件已变化，重新读取后再编辑", 409)
    info = W._file_text(path, new)
    target = dict(kind="text", hash=put_object(db, new), bytes=len(new), bom=info["bom"], eol=info["eol"],
                  mode=original.get("mode", "100644"))
    files = {path: target}
    return store_snapshot(db, dict(before, files=files, workspaceRevision=version(dict(head=None, files=files))))


def prepare(ident, resource, ws, operation, *, check=None, file_effect=None, targets_only=False):
    from .project_activity import project_id

    activity_project = project_id(projects.conversation(ident))
    with FileLock(W.home() / "change-store.lock", check=check), database() as db:
        metadata_capacity(db,16*1024*1024)
        if db.execute("SELECT 1 FROM changes WHERE id=?", (operation["id"],)).fetchone():
            raise W.Problem("history_exists", "动作历史已存在，不覆盖也不重放", 409)
        target=operation.get("target", {})
        targets=[relative_name(ws,p) for p in [target.get("relative_path"), *target.get("relative_paths", [])] if isinstance(p,str) and p]
        if targets_only and not targets:
            raise ValueError("an explicit before-image requires file targets")
        baseline=db.execute("SELECT snapshot FROM baselines WHERE thread=? AND resource=?",(ident,resource['id'])).fetchone()
        run=operation['source'].get('runId')
        run_base=db.execute('SELECT snapshot FROM run_baselines WHERE thread=? AND resource=? AND run=?',(ident,resource['id'],run)).fetchone()
        initial = None
        branch_only = operation['operation'] == 'branch'
        # A new branch points to the same HEAD. Retain its operation without
        # inventing a file baseline; capture that at the first source write.
        if not targets_only and not branch_only and (not baseline or not run_base):
            try:
                initial, _ = snapshot(db, ws, targets, check=check, git_optional=operation.get('fileOnly', False))
            except W.Problem as error:
                if file_effect is None or not (isinstance(error, SourceSnapshotCapacity) or error.code == "history_race"):
                    raise
                initial = store_snapshot(db, dict(version=1, coverage="baseline-unavailable",
                                                  files={}, reason=error.message))
            db.execute("INSERT OR IGNORE INTO baselines VALUES(?,?,?)", (ident, resource['id'], initial))
            db.execute("INSERT OR IGNORE INTO run_baselines VALUES(?,?,?,?)", (ident, resource['id'], run, initial))
        explicit = bool(targets) or branch_only
        before, planned_after = initial, None
        prior = initial or (run_base or baseline or (None,))[0]
        reference = load_snapshot(db, prior) if targets and prior else None
        if explicit or before is None:
            before, observed = snapshot(db, ws, targets, explicit=explicit, check=check, reference=reference)
            if file_effect is not None:
                planned_after = retain_file_effect(db, observed, file_effect)
        baseline = baseline[0] if baseline else (initial or before)
        value = dict(id=operation["id"], conversationId=ident, resourceId=resource["id"],
            activityProject=activity_project,
            workspaceId=ws["id"], resourcePath=resource["path"], source=operation["source"],
            operation=operation["operation"], started=time.time(), state="prepared",
            branch=operation.get("branch"), head=operation.get("head"),
            capturePaths=targets if explicit else None,
            before=before, baseline=baseline, after=None, files=[],
            notice="尚未保留操作后版本，不能宣称修改已完成；历史不会触发原操作重放。")
        if planned_after is not None:
            value["plannedAfter"] = planned_after
            value["projectBaseline"] = "unavailable" if reference["coverage"] == "baseline-unavailable" else "captured"
            if value["projectBaseline"] == "unavailable":
                value["projectBaselineReason"] = reference["reason"]
        db.execute("INSERT INTO changes(id,thread,data) VALUES(?,?,?)", (value["id"], ident, json.dumps(value, ensure_ascii=False)))
        metadata_capacity(db,16*1024*1024)
    return value["id"]


def get_record(db, ident, cid):
    found = db.execute("SELECT data FROM changes WHERE thread=? AND id=?", (ident, cid)).fetchone()
    if not found: raise W.Problem("history_missing", "修改记录不属于当前会话", 404)
    return json.loads(found[0])


def mark_unknown(ident,cid):
    with FileLock(W.home()/'change-store.lock'),database() as db:
        row=get_record(db,ident,cid)
        if row['state']!='prepared':return
        row.pop("plannedAfter", None)
        row.update(state='unknown',finished=time.time(),notice='进程或历史后版本无法确认；原始前版本保留，不重放操作。')
        row['observationOrder']=db.execute('INSERT INTO observations(change_id) VALUES(?)',(cid,)).lastrowid
        row['revision']=version(row)
        db.execute('UPDATE changes SET data=? WHERE thread=? AND id=?',(json.dumps(row,ensure_ascii=False),ident,cid))


def completion(ident,cid,ws):
    """One final observation after the actual owned process family closes."""
    data_root=W.P.data_root().resolve()
    lock=threading.Lock()
    called=False
    def complete():
        nonlocal called
        with lock:
            if called:return
            called=True
        # A runtime root change must never redirect a background receipt.
        if W.P.data_root().resolve()!=data_root:return
        try:
            finish(ident,cid,ws)
        except Exception:
            try:mark_unknown(ident,cid)
            except Exception:pass
    return complete


def finish(
    ident,
    cid,
    ws,
    outcome="observed",
    extra=(),
    verified=(),
    *,
    cancelled_before_effect=False,
    imported_paths=(),
    imported_baselines=None,
):
    with FileLock(W.home() / "change-store.lock"), database() as db:
        metadata_capacity(db)
        row = get_record(db, ident, cid)
        if row["workspaceId"] != ws["id"] or Path(row["resourcePath"]).resolve() != Path(ws["path"]).resolve():
            raise W.Problem("wrong_source", "修改历史不属于此工作区", 403)
        if row["state"] != "prepared":
            raise W.Problem("history_sealed", "历史修改已封存，不用当前文件覆盖", 409)
        planned_after = row.pop("plannedAfter", None)
        if cancelled_before_effect or (planned_after and outcome != "observed"):
            notice = ("仅保留目标操作前版本，未确认操作后版本。" if planned_after
                      else "操作在产生影响前已取消，保留操作前版本。")
            row.update(state="failed" if cancelled_before_effect else outcome, finished=time.time(), notice=notice)
            row["revision"] = version(row)
            db.execute("UPDATE changes SET data=? WHERE thread=? AND id=?",
                       (json.dumps(row, ensure_ascii=False), ident, cid))
            return row
        paths=row.get('capturePaths')
        old = load_snapshot(db, row["before"])
        ci_ws = _path_is_case_insensitive(ws["path"])
        key=lambda p:relative_name(ws,p).casefold() if ci_ws else relative_name(ws,p)
        verified_paths={key(v["path"]):v for v in verified}
        imported_lookup = set()
        for raw_imp in (imported_paths or ()):
            if isinstance(raw_imp, str) and raw_imp:
                try:
                    imported_lookup.add(key(raw_imp))
                except W.Problem:
                    pass
        baseline_lookup = {}
        if isinstance(imported_baselines, dict):
            for raw_bp, raw_bval in imported_baselines.items():
                if isinstance(raw_bp, str) and raw_bp and raw_bval is not None:
                    try:
                        baseline_lookup[key(raw_bp)] = raw_bval
                    except W.Problem:
                        pass
        object_root = (W.home() / "change-objects").resolve()
        if planned_after:
            after = planned_after
            current = load_snapshot(db, after)
            path, target = next(iter(current["files"].items()))
            receipt = verified_paths.get(key(path))
            if not receipt or receipt["before"] != old["files"][path]["hash"] or receipt["after"] != target["hash"]:
                raise W.Problem("history_unconfirmed", "单文件写入回执与已保留的目标版本不一致", 409)
        else:
            after, current = snapshot(db, ws, paths if paths is not None else extra, explicit=paths is not None, reference=old)
        ws_root = Path(ws["path"]).resolve()
        started_ts = row.get("started")
        allow_mtime_import = (
            not planned_after
            and row.get("operation") not in {"write", "restore"}
            and isinstance(started_ts, (int, float))
        )
        changed = []
        for path in sorted(set(old["files"]) | set(current["files"])):
            a = old["files"].get(path, dict(kind="absent",hash=None))
            b = current["files"].get(path, dict(kind="absent",hash=None))
            if a == b and a["kind"] in {"text", "absent", "binary"}: continue
            path_key = key(path)
            expected=verified_paths.get(path_key)
            attributed=bool(expected and a.get("hash")==expected.get("before") and b.get("hash")==expected.get("after"))
            is_newly_present = a["kind"] == "absent" and b["kind"] in {"text", "binary", "large", "symlink"}
            is_imported = False
            imp_baseline_meta = None
            if is_newly_present:
                raw_imp_base = baseline_lookup.get(path_key)
                if raw_imp_base is not None:
                    imp_meta = _cli_blob_meta(db, raw_imp_base, root=object_root)
                    if imp_meta.get("kind") == b.get("kind") and imp_meta.get("hash") is not None and imp_meta.get("hash") == b.get("hash"):
                        is_imported = True
                    else:
                        imp_baseline_meta = imp_meta
                elif path_key in imported_lookup:
                    is_imported = True
                elif allow_mtime_import and not attributed:
                    mtime = _path_mtime(ws_root, path)
                    if mtime is not None and mtime < float(started_ts) - IMPORTED_MTIME_GRACE_SEC:
                        is_imported = True
            if is_imported:
                status = "imported"
                attribution = "imported_existing_file"
            elif imp_baseline_meta is not None:
                status = (
                    "unknown"
                    if b["kind"] not in {"text", "binary"}
                    else "added"
                )
                attribution = "imported_then_edited"
            else:
                status = (
                    "unknown"
                    if a["kind"] not in {"text", "binary", "absent"} or b["kind"] not in {"text", "binary", "absent"}
                    else "added"
                    if a["kind"] == "absent"
                    else "deleted"
                    if b["kind"] == "absent"
                    else "modified"
                )
                attribution = "verified_file_write" if attributed else "observed_during_action"
            entry = dict(path=path, before=a, after=b, status=status, attribution=attribution)
            if imp_baseline_meta is not None:
                entry["importedBaseline"] = imp_baseline_meta
            changed.append(entry)
        changed.sort(key=lambda item: (1 if item.get("status") == "imported" else 0, item["path"]))
        row.update(after=after, finished=time.time(), state=outcome, files=changed,
            coverage=current["coverage"], unsupported=current["unsupported"],
            notice="保留的是明确写入目标或动作期间观察到的 Git 可见源文件变化。外部编辑并不受应用锁控制；未单独核实的变化不能全部归功于 Agent。Git 忽略文件（除明确目标）不包含在全源快照中。")
        if row.get("projectBaseline") == "unavailable":
            row["notice"] = "仅核对本操作指定文件的前后字节。未取得完整工程基线。"
        row['observationOrder']=db.execute('INSERT INTO observations(change_id) VALUES(?)',(cid,)).lastrowid
        row["revision"] = version(row)
        db.execute("UPDATE changes SET data=? WHERE thread=? AND id=?", (json.dumps(row, ensure_ascii=False), ident, cid))
        from .project_activity import record_change

        record_change(db, row)
        metadata_capacity(db)
    if changed:
        from .index import note_atlas_change
        try:
            note_atlas_change(ws["path"], [item["path"] for item in changed])
        except (OSError, ValueError, sqlite3.Error):
            # The graph is a derived index. The sealed history remains authoritative.
            pass
    return row


def _cli_blob_meta(db, raw, *, root=None, staged=None):
    if raw is None:
        return dict(kind="absent", hash=None)
    if isinstance(raw, dict):
        rk = str(raw.get("kind") or "")
        if rk == "unloaded":
            meta = {"kind": "unsupported", "hash": raw.get("hash")}
            if raw.get("bytes") is not None:
                meta["bytes"] = int(raw["bytes"])
            return meta
        if rk in {"large", "symlink", "protected", "unsupported", "absent"}:
            meta = {"kind": rk, "hash": raw.get("hash")}
            if raw.get("bytes") is not None:
                meta["bytes"] = int(raw["bytes"])
            if raw.get("mode") is not None:
                meta["mode"] = str(raw["mode"])
            return meta
    if not isinstance(raw, (bytes, bytearray)):
        raw = str(raw).encode("utf-8", errors="replace")
    raw_bytes = bytes(raw)
    if len(raw_bytes) > W.LIMIT:
        return dict(kind="large", hash=W.digest(raw_bytes), bytes=len(raw_bytes))
    kind = "text"
    try:
        if b"\0" in raw_bytes:
            raise UnicodeError()
        raw_bytes.decode("utf-8-sig")
    except UnicodeError:
        kind = "binary"
    if staged is None:
        digest = put_object(db, raw_bytes, root=root)
    else:
        digest = W.digest(raw_bytes)
        staged[digest] = raw_bytes
    return dict(
        kind=kind,
        hash=digest,
        bytes=len(raw_bytes),
        bom=raw_bytes.startswith(b"\xef\xbb\xbf"),
        eol="CRLF" if b"\r\n" in raw_bytes else "LF",
        mode="100644",
    )


def _merge_cli_baseline_table(db, table_name, key_cols, key_vals, before_files, before_id):
    """Ensure baseline / run_baseline includes `before_files` across multi-chunk CLI persistence."""
    where = " AND ".join(f"{col}=?" for col in key_cols)
    existing = db.execute(f"SELECT snapshot FROM {table_name} WHERE {where}", key_vals).fetchone()
    if not existing:
        placeholders = ",".join("?" for _ in (*key_vals, before_id))
        db.execute(f"INSERT OR IGNORE INTO {table_name} VALUES({placeholders})", (*key_vals, before_id))
        return before_id
    baseline_id = existing[0]
    try:
        base_snap = load_snapshot(db, baseline_id)
        if base_snap.get("coverage") == "cli-workspace-snapshot":
            missing = {k: v for k, v in before_files.items() if k not in (base_snap.get("files") or {})}
            if missing:
                merged_files = dict(base_snap.get("files") or {})
                merged_files.update(missing)
                merged_row = dict(
                    base_snap,
                    files=merged_files,
                    workspaceRevision=version(dict(head=base_snap.get("head"), files=merged_files)),
                    unsupported=sum(f["kind"] not in {"text", "absent"} for f in merged_files.values()),
                )
                baseline_id = store_snapshot(db, merged_row)
                db.execute(f"UPDATE {table_name} SET snapshot=? WHERE {where}", (baseline_id, *key_vals))
    except Exception:
        pass
    return baseline_id


def cli_change_batch_status(ident, resource_id, run_id, action_id=None, *, db=None):
    """Inspect deterministic chunked persistence batch status (completedChunks, missingChunks, status)."""
    if not ident or not resource_id or not run_id:
        return []
    if db is None and not (W.home() / "change-history.sqlite3").is_file():
        return []
    sql = "SELECT batch_key, action_id, total_chunks, completed_chunks, expected_count, status, data FROM cli_change_batches WHERE thread=? AND resource=? AND run_id=?"
    params = [ident, resource_id, run_id]
    if action_id is not None:
        sql += " AND action_id=?"
        params.append(str(action_id))
    sql += " ORDER BY created_at ASC"
    try:
        if db is not None:
            rows = db.execute(sql, params).fetchall()
        else:
            with database() as conn:
                rows = conn.execute(sql, params).fetchall()
    except (W.Problem, sqlite3.Error, OSError):
        return []
    out = []
    for batch_key, aid, total_chunks, completed_raw, expected_count, status, data_raw in rows:
        try:
            completed = sorted({int(x) for x in json.loads(completed_raw)})
        except (ValueError, TypeError):
            completed = []
        try:
            meta = json.loads(data_raw)
        except ValueError:
            meta = {}
        missing = [idx for idx in range(int(total_chunks)) if idx not in set(completed)]
        out.append({
            "batchKey": batch_key,
            "actionId": aid,
            "totalChunks": int(total_chunks),
            "completedChunks": completed,
            "missingChunks": missing,
            "expectedCount": int(expected_count),
            "status": status,
            "chunkChangeIds": meta.get("chunkChangeIds") or {},
            "error": meta.get("error"),
        })
    return out


def _meta_is_verified_version(meta):
    kind = meta.get("kind")
    if kind in {"text", "binary", "absent"}:
        return True
    if kind == "large" and meta.get("hash"):
        return True
    return False


def record_external_cli_changes(
    ident,
    resource,
    ws,
    *,
    run_id,
    action_id,
    engine,
    model="",
    files_diff=(),
    branch=None,
    head=None,
    chunk_size=CLI_CHANGE_CHUNK_SIZE,
    chunk_index=None,
    total_chunks=None,
    scan_incomplete=False,
    scan_issues=(),
    unverified_paths=(),
    on_chunk_before_commit=None,
):
    """Persist complete before/after file snapshots observed for an external CLI turn into Modot's native change history.

    Supports deterministic idempotent chunked persistence keyed by `(thread, resource, runId, actionId, chunkIndex)`
    so large change sets (121 / 201+ files) never lose tail paths, mid-chunk failures expose missing ranges, and
    replay/resume converges without double counting.
    """
    entries = [item for item in (files_diff or ()) if isinstance(item, dict) and item.get("path")]
    norm_scan_issues = [dict(x) for x in (scan_issues or ()) if isinstance(x, dict)]
    norm_unverified = sorted({str(p) for p in (unverified_paths or ()) if p})
    is_scan_incomplete = bool(scan_incomplete or norm_scan_issues or norm_unverified)
    if (not entries and not is_scan_incomplete) or not run_id:
        return None
    from .project_activity import project_id

    activity_project = project_id(projects.conversation(ident))
    object_root = (W.home() / "change-objects").resolve()
    eff_action_id = str(action_id or W.digest(f"{ident}:{resource['id']}:{run_id}:{time.time()}".encode())[:24])
    eff_chunk_size = max(1, int(chunk_size or CLI_CHANGE_CHUNK_SIZE))

    if chunk_index is not None:
        eff_chunk_idx = int(chunk_index)
        eff_total_chunks = max(1, int(total_chunks or 1))
        if not 0 <= eff_chunk_idx < eff_total_chunks:
            raise W.Problem("invalid_cursor", "分片序号超出有效范围")
        chunk_plan = [(eff_chunk_idx, entries)]
        expected_total_entries = len(entries) * eff_total_chunks
    else:
        if not entries:
            eff_total_chunks = 1
            chunk_plan = [(0, [])]
            expected_total_entries = 0
        else:
            chunk_plan = [
                (idx, entries[pos : pos + eff_chunk_size])
                for idx, pos in enumerate(range(0, len(entries), eff_chunk_size))
            ]
            eff_total_chunks = len(chunk_plan)
            expected_total_entries = len(entries)

    batch_key = W.digest(f"{ident}:{resource['id']}:{run_id}:{eff_action_id}".encode())[:32]
    # Freeze the original observations *before* committing chunk zero. Only
    # immutable object references enter the journal, never CLI commands or live paths to reread.
    context = dict(ident=ident, resource={k: str(resource[k]) for k in ("id", "path")},
                   ws={k: str(ws[k]) for k in ("id", "path")}, run_id=run_id,
                   eff_action_id=eff_action_id, activity_project=activity_project, engine=engine,
                   model=model, branch=branch, head=head, eff_total_chunks=eff_total_chunks,
                   norm_scan_issues=norm_scan_issues, norm_unverified=norm_unverified,
                   is_scan_incomplete=is_scan_incomplete)
    with FileLock(W.home() / "change-store.lock"), database() as db:
        prev = db.execute("SELECT total_chunks, data, expected_count, completed_chunks FROM cli_change_batches WHERE batch_key=?",
                          (batch_key,)).fetchone()
        meta = json.loads(prev[1]) if prev else {"chunkChangeIds": {}, "missingChunks": list(range(eff_total_chunks))}
        digests = meta.setdefault("chunkDigests", {})
        if prev and prev[0] != eff_total_chunks:
            raise W.Problem("history_changed", "分片总数与原始记录不一致", 409)
        frozen = []
        staged = {}
        already_done = set(json.loads(prev[3])) if prev else set()
        for idx, items in chunk_plan:
            chunk = []
            for item in items:
                try:
                    rel = relative_name(ws, item["path"])
                except W.Problem:
                    continue
                entry = dict(path=rel, imported=_is_imported_entry(item))
                for field in ("beforeBytes", "afterBytes", "importedBaselineBytes"):
                    if field != "importedBaselineBytes" or item.get(field) is not None:
                        entry[field] = _cli_blob_meta(db, item.get(field), root=object_root, staged=staged)
                chunk.append(entry)
            fingerprint = version([context, idx, chunk])
            if str(idx) in digests and digests[str(idx)] != fingerprint:
                raise W.Problem("history_changed", "分片内容与原始记录不一致，保留原始记录", 409)
            if prev and str(idx) not in digests and idx in already_done:
                # A pre-journal batch has no fingerprint. Check its sealed versions.
                old_id = meta.get("chunkChangeIds", {}).get(str(idx))
                old = get_record(db, ident, old_id) if old_id else {}
                old_files = [(x["path"], x["before"], x["after"]) for x in old.get("files", ())]
                new_files = [(x["path"], x["beforeBytes"], x["afterBytes"]) for x in chunk
                             if x["beforeBytes"] != x["afterBytes"] or not _meta_is_verified_version(x["beforeBytes"])]
                if sorted(old_files, key=str) != sorted(new_files, key=str):
                    raise W.Problem("history_changed", "分片内容与已保存版本不一致", 409)
            digests[str(idx)] = fingerprint
            frozen.append((idx, chunk))
        # Validate every supplied chunk before writing any additional body.
        # A completed replay must not queue another Atlas generation.
        if all(idx in already_done for idx, _ in frozen) and not db.execute(
            "SELECT 1 FROM cli_pending_plans WHERE batch_key=?", (batch_key,)
        ).fetchone():
            ids = meta.get("chunkChangeIds", {})
            return next((get_record(db, ident, ids[str(idx)]) for idx, _ in reversed(frozen)
                         if str(idx) in ids), None)
        for raw_bytes in staged.values():
            put_object(db, raw_bytes, root=object_root)
        if prev and chunk_index is not None:
            expected_total_entries = prev[2]
        now = time.time()
        if prev:
            db.execute("UPDATE cli_change_batches SET data=?, expected_count=? WHERE batch_key=?",
                       (json.dumps(meta, ensure_ascii=False), expected_total_entries, batch_key))
        else:
            db.execute("""INSERT INTO cli_change_batches
                (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                 expected_count, status, data, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, '[]', ?, 'in_progress', ?, ?, ?)""",
                (batch_key, ident, resource["id"], run_id, eff_action_id, eff_total_chunks,
                 expected_total_entries, json.dumps(meta, ensure_ascii=False), now, now))
        plan = dict(**context, batch_key=batch_key, chunk_index=chunk_index, chunk_plan=frozen,
                    expected_total_entries=expected_total_entries)
        plan_id = version(plan)
        db.execute("INSERT OR IGNORE INTO cli_pending_plans VALUES(?,?,?)",
                   (plan_id, batch_key, json.dumps(plan, ensure_ascii=False)))
        metadata_capacity(db)
    return _persist_cli_plan(plan_id, **plan, on_chunk_before_commit=on_chunk_before_commit)


def recover_pending_cli_changes():
    """Called at server startup. Rebuild history and notify Atlas without replaying a tool."""
    if not (W.home() / "change-history.sqlite3").is_file():
        return 0
    with database() as db:
        ids = db.execute("SELECT plan_id FROM cli_pending_plans ORDER BY rowid").fetchall()
    recovered = 0
    for (plan_id,) in ids:
        try:
            with database() as db:
                row = db.execute("SELECT payload FROM cli_pending_plans WHERE plan_id=?", (plan_id,)).fetchone()
            if not row:
                continue
            plan = json.loads(row[0])
            if version(plan) != plan_id:
                raise ValueError("invalid history plan digest")
            for _, chunk in plan["chunk_plan"]:
                for item in chunk:
                    for field in ("beforeBytes", "afterBytes", "importedBaselineBytes"):
                        obj = item.get(field)
                        if obj and obj["kind"] in ("text", "binary"):
                            path = object_path(obj["hash"])
                            if path.is_symlink() or path.stat().st_size != obj["bytes"] or W.digest(path.read_bytes()) != obj["hash"]:
                                raise ValueError("invalid history object")
            _persist_cli_plan(plan_id, **plan)
            recovered += 1
        except Exception as exc:
            # Keep the failed plan and move on to other independent sessions.
            observability.get_logger(__name__).warning(f"[history] pending CLI plan {plan_id[:12]}: {exc}")
    return recovered


def _persist_cli_plan(plan_id, *, ident, resource, ws, run_id, eff_action_id, activity_project,
                      engine, model, branch, head, eff_total_chunks, norm_scan_issues, norm_unverified,
                      is_scan_incomplete, batch_key, chunk_index, chunk_plan, expected_total_entries,
                      on_chunk_before_commit=None):
    from .project_activity import record_change

    all_persisted_paths = []
    last_row = None

    def _chunk_change_id(c_idx):
        if eff_total_chunks == 1:
            return "cli_" + eff_action_id[:48]
        return "cli_" + W.digest(
            f"{ident}:{resource['id']}:{run_id}:{eff_action_id}:chunk:{c_idx}/{eff_total_chunks}".encode()
        )[:28]

    for c_idx, chunk_entries in chunk_plan:
        now = time.time()
        preferred_cid = _chunk_change_id(c_idx)
        try:
            with FileLock(W.home() / "change-store.lock"), database() as db:
                metadata_capacity(db, 16 * 1024 * 1024)

                # Load or initialize batch tracking row
                b_row = db.execute(
                    "SELECT completed_chunks, data, created_at FROM cli_change_batches WHERE batch_key=?",
                    (batch_key,),
                ).fetchone()
                if b_row:
                    try:
                        completed_set = {int(x) for x in json.loads(b_row[0])}
                    except (ValueError, TypeError):
                        completed_set = set()
                    try:
                        batch_meta = json.loads(b_row[1])
                    except ValueError:
                        batch_meta = {}
                    batch_created = float(b_row[2] or now)
                else:
                    completed_set = set()
                    batch_meta = {"chunkChangeIds": {}}
                    batch_created = now

                chunk_change_ids = dict(batch_meta.get("chunkChangeIds") or {})
                cid = preferred_cid

                # Check deterministic idempotency BEFORE creating a duplicate row
                existing_row_raw = db.execute("SELECT thread, data FROM changes WHERE id=?", (cid,)).fetchone()
                if existing_row_raw:
                    ex_thread, ex_data_raw = existing_row_raw
                    try:
                        ex_row = json.loads(ex_data_raw)
                    except ValueError:
                        ex_row = None
                    ex_src = (ex_row.get("source") or {}) if isinstance(ex_row, dict) else {}
                    same_logical_chunk = (
                        ex_thread == ident
                        and isinstance(ex_row, dict)
                        and ex_row.get("resourceId") == resource["id"]
                        and str(ex_src.get("runId") or "") == str(run_id)
                        and str(ex_src.get("actionId") or "") == eff_action_id
                        and int(ex_src.get("chunkIndex", 0)) == c_idx
                        and int(ex_src.get("totalChunks", 1)) == eff_total_chunks
                    )
                    if same_logical_chunk:
                        completed_set.add(c_idx)
                        chunk_change_ids[str(c_idx)] = cid
                        completed_sorted = sorted(completed_set)
                        missing_chunks = [i for i in range(eff_total_chunks) if i not in completed_set]
                        b_status = "complete" if not missing_chunks else "in_progress"
                        batch_meta.update({
                            "chunkChangeIds": chunk_change_ids,
                            "missingChunks": missing_chunks,
                            "error": None if b_status == "complete" else batch_meta.get("error"),
                        })
                        db.execute(
                            """INSERT OR REPLACE INTO cli_change_batches
                               (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                                expected_count, status, data, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                batch_key, ident, resource["id"], run_id, eff_action_id,
                                eff_total_chunks, json.dumps(completed_sorted),
                                max(expected_total_entries, int(batch_meta.get("expectedCount") or 0)),
                                b_status, json.dumps(batch_meta, ensure_ascii=False),
                                batch_created, now,
                            ),
                        )
                        all_persisted_paths.extend(f["path"] for f in (ex_row.get("files") or ()) if isinstance(f, dict) and f.get("path"))
                        last_row = ex_row
                        continue
                    # Different resource/run collided on raw action_id prefix -> use scoped deterministic id
                    cid = "cli_" + W.digest(
                        f"{ident}:{resource['id']}:{run_id}:{eff_action_id}:chunk:{c_idx}/{eff_total_chunks}".encode()
                    )[:28]
                    existing_scoped = db.execute("SELECT data FROM changes WHERE thread=? AND id=?", (ident, cid)).fetchone()
                    if existing_scoped:
                        ex_row = json.loads(existing_scoped[0])
                        completed_set.add(c_idx)
                        chunk_change_ids[str(c_idx)] = cid
                        completed_sorted = sorted(completed_set)
                        missing_chunks = [i for i in range(eff_total_chunks) if i not in completed_set]
                        b_status = "complete" if not missing_chunks else "in_progress"
                        batch_meta.update({
                            "chunkChangeIds": chunk_change_ids,
                            "missingChunks": missing_chunks,
                            "error": None if b_status == "complete" else batch_meta.get("error"),
                        })
                        db.execute(
                            """INSERT OR REPLACE INTO cli_change_batches
                               (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                                expected_count, status, data, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                batch_key, ident, resource["id"], run_id, eff_action_id,
                                eff_total_chunks, json.dumps(completed_sorted),
                                expected_total_entries, b_status,
                                json.dumps(batch_meta, ensure_ascii=False), batch_created, now,
                            ),
                        )
                        all_persisted_paths.extend(f["path"] for f in (ex_row.get("files") or ()) if isinstance(f, dict) and f.get("path"))
                        last_row = ex_row
                        continue

                if on_chunk_before_commit is not None:
                    on_chunk_before_commit(c_idx, eff_total_chunks)

                before_files = {}
                after_files = {}
                changed = []
                for item in chunk_entries:
                    rel = item["path"]
                    a, b = item["beforeBytes"], item["afterBytes"]
                    if a == b and _meta_is_verified_version(a):
                        continue
                    before_files[rel] = a
                    after_files[rel] = b
                    is_imported = (
                        _is_imported_entry(item)
                        and a["kind"] == "absent"
                        and b["kind"] in {"text", "binary", "large", "symlink"}
                    )
                    imp_base_meta = None
                    if not is_imported and item.get("importedBaselineBytes") is not None:
                        imp_base_meta = item["importedBaselineBytes"]
                    if is_imported:
                        status = "imported"
                        attribution = "imported_existing_file"
                    elif imp_base_meta is not None and a["kind"] == "absent":
                        status = "unknown" if not _meta_is_verified_version(b) else "added"
                        attribution = "imported_then_edited"
                    else:
                        status = (
                            "unknown"
                            if not _meta_is_verified_version(a) or not _meta_is_verified_version(b)
                            else "added"
                            if a["kind"] == "absent"
                            else "deleted"
                            if b["kind"] == "absent"
                            else "modified"
                        )
                        attribution = "observed_during_action"
                    ch_entry = dict(
                        path=rel,
                        before=a,
                        after=b,
                        status=status,
                        attribution=attribution,
                    )
                    if imp_base_meta is not None:
                        ch_entry["importedBaseline"] = imp_base_meta
                    changed.append(ch_entry)

                if not changed and not (is_scan_incomplete and c_idx == 0):
                    completed_set.add(c_idx)
                    completed_sorted = sorted(completed_set)
                    missing_chunks = [i for i in range(eff_total_chunks) if i not in completed_set]
                    if eff_total_chunks > 1 or b_row is not None:
                        b_status = "complete" if not missing_chunks else "in_progress"
                        batch_meta.update({"chunkChangeIds": chunk_change_ids, "missingChunks": missing_chunks})
                        db.execute(
                            """INSERT OR REPLACE INTO cli_change_batches
                               (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                                expected_count, status, data, created_at, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                batch_key, ident, resource["id"], run_id, eff_action_id,
                                eff_total_chunks, json.dumps(completed_sorted),
                                expected_total_entries, b_status,
                                json.dumps(batch_meta, ensure_ascii=False), batch_created, now,
                            ),
                        )
                    continue

                changed.sort(key=lambda entry: (1 if entry.get("status") == "imported" else 0, entry["path"]))

                before_row = dict(
                    version=1,
                    files=before_files,
                    workspaceRevision=version(dict(head=head, files=before_files)),
                    head=head,
                    coverage="cli-workspace-snapshot",
                    ignoredFilesIncluded=False,
                    unsupported=sum(f["kind"] not in {"text", "absent"} for f in before_files.values()),
                )
                after_row = dict(
                    version=1,
                    files=after_files,
                    workspaceRevision=version(dict(head=head, files=after_files)),
                    head=head,
                    coverage="cli-workspace-snapshot",
                    ignoredFilesIncluded=False,
                    unsupported=sum(f["kind"] not in {"text", "absent"} for f in after_files.values()),
                )
                before_id = store_snapshot(db, before_row)
                after_id = store_snapshot(db, after_row)

                baseline_id = _merge_cli_baseline_table(
                    db, "baselines", ("thread", "resource"), (ident, resource["id"]), before_files, before_id
                )
                _merge_cli_baseline_table(
                    db, "run_baselines", ("thread", "resource", "run"), (ident, resource["id"], run_id), before_files, before_id
                )

                source_obj = dict(
                    runId=run_id,
                    actionId=eff_action_id,
                    actor="agent",
                    tool=f"cli:{engine}",
                    model=model or engine,
                    batchKey=batch_key,
                    chunkIndex=c_idx,
                    totalChunks=eff_total_chunks,
                )
                notice_txt = f"外部 CLI（{engine}）本轮运行前后工作目录快照核对的真实文件变化，已留存前后字节供差异审查。"
                if is_scan_incomplete:
                    notice_txt = f"外部 CLI（{engine}）工作目录扫描不完整（{len(norm_unverified)} 项未核实），未核实条目未计为确认删除或无改动。"
                row = dict(
                    id=cid,
                    conversationId=ident,
                    resourceId=resource["id"],
                    activityProject=activity_project,
                    workspaceId=ws["id"],
                    resourcePath=resource["path"],
                    source=source_obj,
                    operation="cli_turn",
                    started=now,
                    finished=now,
                    state="observed",
                    branch=branch,
                    head=head,
                    capturePaths=sorted(before_files.keys()),
                    before=before_id,
                    baseline=baseline_id,
                    after=after_id,
                    files=changed,
                    coverage="cli-workspace-snapshot-incomplete" if is_scan_incomplete else "cli-workspace-snapshot",
                    unsupported=after_row["unsupported"],
                    notice=notice_txt,
                )
                if is_scan_incomplete:
                    row["scanIncomplete"] = True
                    row["scanIssues"] = norm_scan_issues
                    row["unverifiedPaths"] = norm_unverified
                row["observationOrder"] = db.execute("INSERT INTO observations(change_id) VALUES(?)", (cid,)).lastrowid
                row["revision"] = version(row)
                db.execute(
                    "INSERT INTO changes(id,thread,data) VALUES(?,?,?)",
                    (cid, ident, json.dumps(row, ensure_ascii=False)),
                )
                record_change(db, row)

                completed_set.add(c_idx)
                chunk_change_ids[str(c_idx)] = cid
                completed_sorted = sorted(completed_set)
                missing_chunks = [i for i in range(eff_total_chunks) if i not in completed_set]
                b_status = "complete" if not missing_chunks else "in_progress"
                batch_meta.update({
                    "chunkChangeIds": chunk_change_ids,
                    "missingChunks": missing_chunks,
                    "expectedCount": expected_total_entries,
                    "error": None if b_status == "complete" else batch_meta.get("error"),
                })
                db.execute(
                    """INSERT OR REPLACE INTO cli_change_batches
                       (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                        expected_count, status, data, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        batch_key, ident, resource["id"], run_id, eff_action_id,
                        eff_total_chunks, json.dumps(completed_sorted),
                        expected_total_entries, b_status,
                        json.dumps(batch_meta, ensure_ascii=False), batch_created, now,
                    ),
                )
                metadata_capacity(db)
                all_persisted_paths.extend(item["path"] for item in changed)
                last_row = row
        except Exception as exc:
            # Record partial/failed batch state with missing range so callers/ranges never report complete
            try:
                with FileLock(W.home() / "change-store.lock"), database() as db_err:
                    b_prev = db_err.execute(
                        "SELECT completed_chunks, data, created_at FROM cli_change_batches WHERE batch_key=?",
                        (batch_key,),
                    ).fetchone()
                    if b_prev:
                        done_set = {int(x) for x in json.loads(b_prev[0])}
                        meta_prev = json.loads(b_prev[1])
                        created_prev = float(b_prev[2] or now)
                    else:
                        done_set = set()
                        meta_prev = {"chunkChangeIds": {}}
                        created_prev = now
                    missing_now = [i for i in range(eff_total_chunks) if i not in done_set]
                    meta_prev.update({
                        "missingChunks": missing_now,
                        "failedChunk": c_idx,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                    db_err.execute(
                        """INSERT OR REPLACE INTO cli_change_batches
                           (batch_key, thread, resource, run_id, action_id, total_chunks, completed_chunks,
                            expected_count, status, data, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            batch_key, ident, resource["id"], run_id, eff_action_id,
                            eff_total_chunks, json.dumps(sorted(done_set)),
                            expected_total_entries, "failed",
                            json.dumps(meta_prev, ensure_ascii=False), created_prev, time.time(),
                        ),
                    )
            except Exception:
                pass
            raise

    # A manual last chunk can finish an interrupted whole-batch plan.
    # Include its earlier committed paths in the Atlas notification before
    # retiring the pending plans. Keep all plans if notification fails.
    finished_plans = [(plan_id,)]
    if chunk_index is not None and len(completed_set) == eff_total_chunks:
        with database() as db:
            other_plans = db.execute(
                "SELECT plan_id FROM cli_pending_plans WHERE batch_key=? AND plan_id<>?",
                (batch_key, plan_id),
            ).fetchall()
            if other_plans:
                for cid in chunk_change_ids.values():
                    all_persisted_paths.extend(f["path"] for f in get_record(db, ident, cid)["files"])
                finished_plans.extend(other_plans)
    if all_persisted_paths:
        try:
            from .index import note_atlas_change
            note_atlas_change(ws["path"], list(dict.fromkeys(all_persisted_paths)))
        except (OSError, ValueError, sqlite3.Error):
            # Retry derived index notification at startup. Committed rows are idempotent.
            return last_row
    with database() as db:
        db.executemany("DELETE FROM cli_pending_plans WHERE plan_id=?", finished_plans)
    return last_row


def candidate_baseline(db, ident, resource_id, source_path, runs):
    for run in dict.fromkeys(runs):
        row = db.execute(
            """SELECT snapshot FROM run_baselines WHERE thread=? AND resource=? AND run=?
               AND ?=(SELECT json_extract(data,'$.resourcePath') FROM changes WHERE thread=? AND
                   json_extract(data,'$.resourceId')=? AND json_extract(data,'$.source.runId')=?
                   ORDER BY seq LIMIT 1)""",
            (ident, resource_id, run, source_path, ident, resource_id, run),
        ).fetchone()
        if row:
            return None if load_snapshot(db, row[0])["coverage"] == "baseline-unavailable" else row[0]
    return None


def workspace_matches_write(ident, operation, ws):
    """At a restoration boundary, compare the whole source with retained events.

    File writes no longer carry a guessed whole-project Git revision. Reuse
    the original full baseline and observed after-images, up to this write.
    Any unrecorded external edit remains a project advance requiring review.
    """
    with FileLock(W.home() / "change-store.lock"), database() as db:
        row = get_record(db, ident, operation["id"])
        run = row["source"].get("runId")
        baseline = db.execute("SELECT snapshot FROM run_baselines WHERE thread=? AND resource=? AND run=?",
                              (ident, row["resourceId"], run)).fetchone()
        if not baseline or not row.get("observationOrder"):
            return None
        base = load_snapshot(db, baseline[0])
        if base["coverage"] == "baseline-unavailable":
            return None
        expected = dict(base["files"])
        records = db.execute("""SELECT data FROM changes WHERE thread=?
            AND json_extract(data,'$.resourceId')=? AND json_extract(data,'$.source.runId')=?
            AND json_extract(data,'$.observationOrder')<=? ORDER BY json_extract(data,'$.observationOrder')""",
            (ident, row["resourceId"], run, row["observationOrder"]))
        for (raw,) in records:
            record = json.loads(raw)
            if record["resourcePath"] != ws["path"] or record["state"] != "observed":
                return False
            for file in record["files"]:
                expected[file["path"]] = file["after"]
        try:
            _, current = snapshot(db, ws, git_optional=bool(operation.get("fileOnly") and operation.get("gitContext") is None))
        except SourceSnapshotCapacity:
            return None
        if any(meta.get("hash") is None and meta["kind"] != "absent"
               for files in (expected, current["files"]) for meta in files.values()):
            return None
        def fingerprints(files):
            return {p: (m["kind"], m.get("hash"), m.get("mode"))
                    for p, m in files.items() if m["kind"] != "absent"}
        return fingerprints(expected) == fingerprints(current["files"])


def authorize(ident, row):
    thread = projects.conversation(ident)
    from .subtasks import audit_child
    audit_child(ident, row["resourceId"])
    if row["resourceId"] in thread.get("reclaimedCheckouts", {}):
        receipt = projects.reclaimed_receipts(thread, projects._scope(thread)).get(row["resourceId"])
        if not receipt or receipt["pathVersion"] != W.digest(row["resourcePath"].encode()):
            raise W.Problem("resource_denied", "修改历史资料已不在当前读取范围内", 403)
        return receipt
    resource = projects.retained_code(ident, row["resourceId"])
    captured = next((r for r in thread.get("resourceSnapshot", {}).get("resources", []) if r["id"] == row["resourceId"]), None)
    transitioned = projects.switched_code(thread, row["resourceId"])
    if (not resource or resource["path"] != row["resourcePath"]
            or (not transitioned and (not captured or captured.get("path") != row["resourcePath"]))):
        raise W.Problem("resource_denied", "修改历史资料已不在当前读取范围内", 403)
    return resource


def authorized_record(ident, cid):
    with database() as db: row = get_record(db, ident, cid)
    authorize(ident, row)
    if row.get("revision"):
        raw = {k:v for k,v in row.items() if k != "revision"}
        if version(raw) != row["revision"]: raise W.Problem("history_changed", "修改记录已变化", 409)
    return row


def detail(ident, cid, files_offset=0):
    row = authorized_record(ident, cid)
    if type(files_offset) is not int or not 0 <= files_offset <= len(row["files"]):
        raise W.Problem("invalid_cursor", "修改文件列表游标无效")
    # Private absolute resource locations stay inside the store.
    public = {k:v for k,v in row.items() if k not in {"resourcePath", "plannedAfter"}}
    files, totals = summarize_files(row["files"])
    public.update(files=files[files_offset:files_offset+100], fileOffset=files_offset, totals=totals,
        fileCount=len(row["files"]), hasMoreFiles=files_offset+100<len(row["files"]))
    return public


def listing(ident, before=None, action_id=None):
    projects.conversation(ident)
    try: cursor = int(before) if before is not None else 9223372036854775807
    except (ValueError, TypeError): raise W.Problem("invalid_cursor", "修改列表游标无效")
    with database() as db:
        if action_id is not None and (not isinstance(action_id,str) or not 1<=len(action_id)<=256):
            raise W.Problem('invalid_action','动作身份无效')
        rows = db.execute("SELECT seq,data FROM changes WHERE thread=? AND seq<?"+
            (" AND json_extract(data,'$.source.actionId')=?" if action_id is not None else "")+
            " ORDER BY seq DESC LIMIT 31", (ident,cursor,action_id) if action_id is not None else (ident,cursor)).fetchall()
    items=[]
    for seq, raw in rows[:30]:
        row=json.loads(raw)
        public={k:row.get(k) for k in ("id","source","operation","started","state","revision","resourceId","notice")}
        try:
            authorize(ident,row)
            public.update(fileCount=len(row["files"]), files=[dict(index=i,path=f["path"],status=f["status"]) for i,f in enumerate(row["files"][:10])], filesExcerpt=len(row["files"])>10, access="readable")
        except W.Problem as error:
            if error.code != "resource_denied": raise
            public.update(access="denied",files=[],fileCount=None)
        items.append(public)
    return dict(changes=items, hasMore=len(rows)>30, nextBefore=rows[29][0] if len(rows)>30 else None,
        notice="历史源版本独立于当前 Git 差异。执行命令期间观察到的变化仍需核对外部编辑；忽略输出和不支持文件明确标记。")


def raw_content(meta):
    if meta["kind"] == "absent": return None
    if meta["kind"] != "text" or not meta.get("hash"):
        raise W.Problem("history_unsupported", "该版本为二进制、大文件、链接或不可读资料；不以当前文件代替历史", 415)
    path = object_path(meta["hash"])
    if not path.is_file() or path.is_symlink() or path.stat().st_size > W.LIMIT:
        raise W.Problem("history_missing", "源文件版本已缺失或超出边界", 410)
    raw = path.read_bytes()
    if W.digest(raw) != meta["hash"]: raise W.Problem("history_changed", "源文件版本内容已变化", 409)
    return raw


def content(meta):
    return (raw_content(meta) or b'').decode('utf-8-sig')


def diff_inputs(item, side, redact=lambda value: value):
    left_meta = item["before"]
    if (
        side == "after"
        and item.get("attribution") == "imported_then_edited"
        and isinstance(item.get("importedBaseline"), dict)
        and item["importedBaseline"].get("kind") == "text"
        and item["importedBaseline"].get("hash")
    ):
        left_meta = item["importedBaseline"]
    a = redact(content(left_meta)).replace('\r\n', '\n')
    b = redact(content(item[side])).replace('\r\n', '\n')
    al, bl = a.splitlines(keepends=True), b.splitlines(keepends=True)
    if len(al) + len(bl) > 200000:
        raise W.Problem("diff_capacity", "差异行数过多，请分页读取完整前后文件；未截断为完整差异", 413)
    return a, b, al, bl


def summarize_files(files):
    """Return bounded line counts for retained text versions, never live files."""
    result = []
    additions = deletions = uncounted = imported = size = counted_genuine = 0
    for item in files:
        entry = dict(item)
        if _is_imported_entry(item):
            entry.update(additions=0, deletions=0)
            imported += 1
            result.append(entry)
            continue
        a, b = item["before"], item["after"]
        size += (a.get("bytes") or 0) + (b.get("bytes") or 0)
        counted_genuine += 1
        try:
            if counted_genuine > 250 or size > 24 * 1024 * 1024 or item["status"] == "unknown":
                raise W.Problem("diff_unavailable", "未统计差异行数")
            _, _, al, bl = diff_inputs(item, "after")
            added = removed = 0
            for tag, first, last, start, end in difflib.SequenceMatcher(None, al, bl).get_opcodes():
                if tag != "equal":
                    added += end - start
                    removed += last - first
            entry.update(additions=added, deletions=removed)
            additions += added
            deletions += removed
        except W.Problem:
            uncounted += 1
        result.append(entry)
    totals = dict(additions=additions, deletions=deletions, uncounted=uncounted)
    if imported:
        totals["imported"] = imported
    return result, totals


def file_page(ident, cid, index, revision, view="diff", after=0, context=3, line=None,hunk=None):
    row = authorized_record(ident, cid)
    return read_file_page(row,index,revision,view,after,context,line,hunk)


def read_file_page(row,index,revision,view='diff',after=0,context=3,line=None,hunk=None,*,redact=lambda value: value):
    if not row.get("revision") or row["revision"] != revision:
        raise W.Problem("history_changed", "请选择已封存的同一修改版本", 409)
    if type(index) is not int or not 0 <= index < len(row["files"]) or type(after) is not int or after < 0:
        raise W.Problem("invalid_cursor", "修改历史文件或游标无效")
    item = row["files"][index]
    if view in {"before", "after", "staged"}:
        if view not in item:raise W.Problem('history_missing','该记录未保留所选代码层，不用当前文件代替',404)
        text = redact(content(item[view]))
        if line is not None:
            if type(line) is not int or not 1<=line<=text.count('\n')+1:raise W.Problem('invalid_cursor','目标代码行超出所选版本范围')
            after=0
            for _ in range(line-1):after=text.find('\n',after)+1
        if after > len(text): raise W.Problem("invalid_cursor", "文件游标超出范围")
        return dict(text=text[after:after+16000], next=min(len(text),after+16000),
            hasMore=after+16000<len(text), revision=revision, complete=True, path=item["path"], view=view,
            lineStart=text.count('\n',0,after)+1,columnStart=after-text.rfind('\n',0,after)-1,totalTextLines=text.count('\n')+1)
    if view not in {"diff","staged-diff"}: raise W.Problem("invalid_view", "未知修改历史视图")
    if view=='staged-diff' and 'staged' not in item:raise W.Problem('history_missing','该记录未保留暂存差异',404)
    # Byte versions and EOL metadata remain exact; code-line counts do not
    # turn every CRLF line into a semantic source edit.
    a, b, al, bl = diff_inputs(item, "staged" if view == "staged-diff" else "after", redact)
    if type(context) is not int or context not in {3,10,100000}:raise W.Problem('invalid_context','请选择 3 行、10 行或全部差异上下文')
    label=json.dumps(item['path'],ensure_ascii=False) if any(ord(c)<32 or ord(c)==127 for c in item['path']) else item['path']
    source_lines = list(difflib.unified_diff(al, bl, fromfile="a/"+label, tofile="b/"+label, n=context))
    if _is_imported_entry(item):
        additions = 0
        deletions = 0
    else:
        additions=sum(line.startswith('+') for line in source_lines[2:])
        deletions=sum(line.startswith('-') for line in source_lines[2:])
    lines=[]
    for line in source_lines:
        lines.append(line if line.endswith('\n') else line+'\n')
        if not line.endswith('\n'):
            lines.append('\\ No newline at end of file\n')
    hunk_offsets=[i for i,value in enumerate(lines) if value.startswith('@@ ')]
    if hunk is not None:
        if type(hunk) is not int or not 0<=hunk<len(hunk_offsets):raise W.Problem('invalid_cursor','改动区块编号无效')
        after=hunk_offsets[hunk]
    if after > len(lines): raise W.Problem("invalid_cursor", "差异游标超出范围")
    old_line=new_line=0;in_hunk=False
    for value in lines[:after]:
        match=re.match(r'^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@',value)
        if match:old_line,new_line=map(int,match.groups());in_hunk=True
        elif in_hunk:
            if value.startswith('-'):old_line+=1
            elif value.startswith('+'):new_line+=1
            elif value.startswith(' '):old_line+=1;new_line+=1
    return dict(text="".join(lines[after:after+300]), next=min(len(lines),after+300),
        hasMore=after+300<len(lines), complete=True, revision=revision, path=item["path"], view=view,
        additions=additions, deletions=deletions, totalLines=len(lines),oldLineStart=old_line,
        newLineStart=new_line,inHunk=in_hunk,oldTextLines=a.count('\n')+1,newTextLines=b.count('\n')+1,
        totalHunks=len(hunk_offsets),currentHunk=max([i for i,offset in enumerate(hunk_offsets) if offset<=after] or [0]))


def search_file(row,index,revision,view,query,after=0,case_sensitive=False):
    if row.get('revision')!=revision:raise W.Problem('history_changed','搜索需要同一保留代码版本',409)
    if type(index) is not int or not 0<=index<len(row['files']) or view not in {'before','after','staged'}:
        raise W.Problem('invalid_view','请选择要搜索的完整文件版本')
    if not isinstance(query,str) or not 1<=len(query)<=256 or type(after) is not int or after<0:
        raise W.Problem('invalid_query','搜索文字或位置无效')
    item=row['files'][index]
    if view not in item:raise W.Problem('history_missing','该记录未保留所选文件层',404)
    text=content(item[view])
    if after>len(text):raise W.Problem('invalid_cursor','搜索位置超出文件范围')
    pattern=re.compile(re.escape(query),0 if case_sensitive else re.IGNORECASE)
    matches=[]
    for match in pattern.finditer(text,after):
        if len(matches)>=21:break
        start=text.rfind('\n',0,match.start())+1
        end=text.find('\n',match.end());end=len(text) if end<0 else end
        matches.append(dict(offset=match.start(),end=match.end(),line=text.count('\n',0,match.start())+1,
            column=match.start()-start,preview=text[start:min(end,start+200)],previewClipped=end-start>200))
    return dict(matches=matches[:20],next=matches[19]['end'] if len(matches)>20 else len(text),
        hasMore=len(matches)>20,complete=True,revision=revision,path=item['path'],view=view)


def route(ident, parts, method, query):
    if method != "GET": raise W.Problem("not_found", "修改历史仅提供只读接口", 404)
    get=lambda key,default=None:(query.get(key) or [default])[0]
    if not parts: return 200,listing(ident,get("before"),get('actionId'))
    if len(parts)==1: return 200,detail(ident,parts[0],int(get("fileOffset","0")))
    if len(parts)==3 and parts[1]=="files":
        return 200,file_page(ident,parts[0],int(parts[2]),get("revision"),get("view","diff"),int(get("after","0")),int(get('context','3')),int(get('line')) if get('line') is not None else None,int(get('hunk')) if get('hunk') is not None else None)
    if len(parts)==4 and parts[1]=='files' and parts[3]=='search':
        return 200,search_file(authorized_record(ident,parts[0]),int(parts[2]),get('revision'),get('view','after'),get('query'),int(get('after','0')),get('case')=='1')
    raise W.Problem("not_found", "修改历史接口不存在", 404)
