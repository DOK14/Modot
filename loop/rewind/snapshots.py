"""Workspace resolution, pre-turn checkpoint capture/load/GC, pre-mutation disk backups, validation, and volume case-rename semantics."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any
import uuid

from . import _tr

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
        from .. import projects as _PRJ

        if conv_id and (_tr().W.registry().get("threads") or {}).get(conv_id):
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
        internal_convs = _tr().resolve_path(_tr().W.home() / "conversations")
    except Exception:
        internal_convs = None

    fallback_roots: list[Path] = []
    if work_root:
        fallback_roots.append(Path(work_root))
    session_file = run_path / "session.json"
    if session_file.is_file():
        try:
            st = json.loads(_tr().read_text(session_file))
            if isinstance(st, dict) and st.get("cwd"):
                fallback_roots.append(Path(st["cwd"]))
        except Exception:
            pass

    for fr in fallback_roots:
        try:
            res = _tr().resolve_path(fr)
        except OSError:
            continue
        if not _tr().io_path(res).is_dir():
            continue
        is_internal_conv = bool(internal_convs and res.is_relative_to(internal_convs))
        if not is_internal_conv or not candidates:
            candidates.append(res)

    seen: set[str] = set()
    result: list[str] = []
    run_resolved: Path | None = None
    try:
        run_resolved = _tr().resolve_path(run_path)
    except OSError:
        run_resolved = None

    for cand in candidates:
        try:
            res = _tr().resolve_path(cand)
        except OSError:
            continue
        if not _tr().io_path(res).is_dir():
            continue
        if run_resolved is not None and res == run_resolved:
            continue
        key = _tr()._path_dedup_key(res)
        if key not in seen:
            seen.add(key)
            result.append(str(res))
    return result


def _capture_git_workspace(run_dir: Path, root: Path) -> dict[str, Any]:
    rc_h, head_b, _ = _tr()._git_run(root, "rev-parse", "--verify", "HEAD")
    before_head = head_b.decode("utf-8", errors="replace").strip() if rc_h == 0 else ""
    before_branch = _tr()._git_current_branch(root)

    rc_s, st_b, _ = _tr()._git_run(root, "status", "--porcelain=v1", "-uall", "-z")
    dirty_map = _tr()._parse_git_status_z(st_b) if rc_s == 0 else {}

    before_dirty: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    total_stored = 0

    for rel in sorted(dirty_map.keys()):
        xy = dirty_map[rel]
        if _tr()._should_ignore_rel(root, rel, is_git=True):
            continue
        target = _tr()._safe_target_path(root, rel)
        if target is None:
            continue
        io_t = _tr().io_path(target)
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
        if size > _tr().GIT_MAX_FILE_BYTES:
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
        if _tr()._is_ephemeral_mcp_file(root, rel, raw=raw):
            continue
        digest = _tr()._sha256_bytes(raw)
        already_cached = _tr().io_path(_tr()._blobs_dir(run_dir) / digest).is_file()
        if not already_cached and total_stored + len(raw) > _tr().GIT_MAX_TOTAL_BYTES:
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
        blob_id, written = _tr()._store_blob(run_dir, raw)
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
        "root": str(_tr().resolve_path(root)),
        "mode": "git",
        "beforeHead": before_head,
        "beforeBranch": before_branch,
        "beforeDirty": before_dirty,
        "skipped": skipped,
    }


def _excluded_subdirs_for_fs(root: Path, run_dir: Path) -> set[Path]:
    excluded: set[Path] = set()
    root_res = _tr().resolve_path(root)
    for candidate in (run_dir, _tr().W.P.data_root() / "runs"):
        try:
            cand_res = _tr().resolve_path(candidate)
            if cand_res != root_res and cand_res.is_relative_to(root_res):
                excluded.add(cand_res)
        except OSError:
            pass
    return excluded


def _walk_fs_files(root: Path, run_dir: Path) -> tuple[dict[str, Path], bool]:
    root_res = _tr().resolve_path(root)
    excluded = _tr()._excluded_subdirs_for_fs(root_res, run_dir)
    found: dict[str, Path] = {}
    truncated = False
    count = 0

    for base, dirs, names in os.walk(str(root_res), followlinks=False):
        base_path = Path(base)
        kept_dirs: list[str] = []
        for dname in sorted(dirs):
            if dname in _tr()._FS_IGNORE_DIRS:
                continue
            full_d = base_path / dname
            try:
                if _tr()._is_link_or_junction(full_d):
                    continue
                d_res = _tr().resolve_path(full_d)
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
                if _tr()._is_link_or_junction(full_f):
                    continue
                rel = full_f.relative_to(root_res).as_posix()
            except (OSError, ValueError):
                continue
            if _tr()._should_ignore_rel(root_res, rel, is_git=False):
                continue
            count += 1
            if count > _tr().FS_MAX_FILES:
                truncated = True
                return found, truncated
            found[rel] = full_f
    return found, truncated


def _capture_fs_workspace(run_dir: Path, root: Path) -> dict[str, Any]:
    root_res = _tr().resolve_path(root)
    found, truncated = _tr()._walk_fs_files(root_res, run_dir)
    files: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    total_stored = 0

    for rel, full_f in found.items():
        io_f = _tr().io_path(full_f)
        try:
            st = io_f.stat()
        except OSError:
            continue
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        file_mode = int(st.st_mode) & 0o777
        if size > _tr().FS_MAX_FILE_BYTES:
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
        if _tr()._is_ephemeral_mcp_file(root_res, rel, raw=raw):
            continue
        digest = _tr()._sha256_bytes(raw)
        already_cached = _tr().io_path(_tr()._blobs_dir(run_dir) / digest).is_file()
        if not already_cached and total_stored + len(raw) > _tr().FS_MAX_TOTAL_BYTES:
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
        blob_id, written = _tr()._store_blob(run_dir, raw)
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
    cp_dir = _tr()._checkpoints_dir(run_dir)
    if cp_dir.is_dir():
        for cp_file in cp_dir.glob("*.json"):
            try:
                data = json.loads(_tr().read_text(cp_file))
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

    bk_dir = _tr()._backups_dir(run_dir)
    if bk_dir.is_dir():
        for manifest_path in bk_dir.glob("*/manifest.json"):
            try:
                manifest = json.loads(_tr().read_text(manifest_path))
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
    bdir = _tr()._blobs_dir(run_dir)
    if not bdir.is_dir():
        return 0
    keep = _tr()._collect_referenced_blobs(run_dir)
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


def _prune_checkpoints(run_dir: Path, keep: int | None = None) -> None:
    if keep is None:
        keep = _tr().MAX_CHECKPOINTS
    cp_dir = _tr()._checkpoints_dir(run_dir)
    if not cp_dir.is_dir():
        return
    rows: list[tuple[float, Path]] = []
    for p in cp_dir.glob("*.json"):
        created = 0.0
        try:
            data = json.loads(_tr().read_text(p))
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
    _tr()._gc_orphan_blobs(run_dir)


def _prune_backups(run_dir: Path, keep: int | None = None) -> None:
    if keep is None:
        keep = _tr().MAX_BACKUPS
    bk_dir = _tr()._backups_dir(run_dir)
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
                created = float(json.loads(_tr().read_text(mf)).get("createdAt") or sub.stat().st_mtime)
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
    _tr()._gc_orphan_blobs(run_dir)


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

    with _tr().FileLock(rdir / "rewind.lock"):
        events_exists = _tr().io_path(ev_path).is_file()
        events_offset = int(_tr().io_path(ev_path).stat().st_size) if events_exists else 0

        has_session = False
        session_blob: str | None = None
        if _tr().io_path(sp).is_file():
            try:
                sess_bytes = _tr().io_path(sp).read_bytes()
                session_blob, _ = _tr()._store_blob(rdir, sess_bytes)
                has_session = True
            except OSError:
                has_session = False

        ws_records: list[dict[str, Any]] = []
        seen_roots: set[str] = set()
        for raw_ws in workspaces or ():
            if not raw_ws:
                continue
            try:
                ws_root = _tr().resolve_path(Path(raw_ws))
            except OSError:
                continue
            if not _tr().io_path(ws_root).is_dir():
                continue
            key = _tr()._path_dedup_key(ws_root)
            if key in seen_roots:
                continue
            seen_roots.add(key)
            if _tr()._is_git_repo_root(ws_root):
                ws_records.append(_tr()._capture_git_workspace(rdir, ws_root))
            else:
                ws_records.append(_tr()._capture_fs_workspace(rdir, ws_root))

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
        cp_dir = _tr()._checkpoints_dir(rdir)
        cp_dir.mkdir(parents=True, exist_ok=True)
        safe_rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", rid)[:80]
        _tr().atomic_json(cp_dir / f"{safe_rid}.json", checkpoint)
        _tr()._prune_checkpoints(rdir, keep=_tr().MAX_CHECKPOINTS)
        return checkpoint


def load_turn_checkpoint(run_dir: Path | str, run_id: str) -> dict[str, Any] | None:
    rdir = Path(run_dir)
    rid = str(run_id or "").strip()
    if not rid:
        return None
    cp_dir = _tr()._checkpoints_dir(rdir)
    if not cp_dir.is_dir():
        return None
    safe_rid = re.sub(r"[^A-Za-z0-9_.-]+", "_", rid)[:80]
    direct = cp_dir / f"{safe_rid}.json"
    if _tr().io_path(direct).is_file():
        try:
            data = json.loads(_tr().read_text(direct))
            if isinstance(data, dict) and data.get("runId") == rid:
                return data
        except Exception:
            pass
    for p in cp_dir.glob("*.json"):
        try:
            data = json.loads(_tr().read_text(p))
            if isinstance(data, dict) and data.get("runId") == rid:
                return data
        except Exception:
            continue
    return None


def _display_rel(ws_root: Path, rel: str, multi_ws: bool) -> str:
    if not multi_ws:
        return rel
    name = ws_root.name or str(ws_root)
    return f"{name}/{rel}"


def _is_ancestor_rel(anc: str, desc: str) -> bool:
    """判断规范相对路径 `anc` 是否是 `desc` 的严格祖先路径（兼容大小写不敏感文件系统）。"""
    a = _tr()._rel_key(anc).rstrip("/")
    d = _tr()._rel_key(desc).rstrip("/")
    if not a or not d or a == d:
        return False
    return d.startswith(a + "/")


def _paths_conflict_hierarchy(rel_a: str, rel_b: str) -> bool:
    ka = _tr()._rel_key(rel_a).rstrip("/")
    kb = _tr()._rel_key(rel_b).rstrip("/")
    if not ka or not kb:
        return False
    return ka == kb or kb.startswith(ka + "/") or ka.startswith(kb + "/")


def _backup_disk_before_mutate(run_dir: Path, target: Path, rel: str, action: str) -> dict[str, Any]:
    """在修改或删除工作区文件前，按块流式将当前字节与权限位持久化至 `rewind-blobs` 并核对可读性。"""
    if _tr()._is_link_or_junction(target):
        raise OSError(f"目标路径包含符号链接或目录联接，拒绝备份与修改：{rel}")
    io_t = _tr().io_path(target)
    try:
        is_file = io_t.is_file()
    except NotADirectoryError:
        is_file = False
    if is_file:
        st = io_t.stat()
        file_mode = int(st.st_mode) & 0o777
        blob_id, actual_size, _ = _tr()._store_blob_from_file(run_dir, target)
        ok_blob, reason = _tr()._verify_blob_readable(run_dir, blob_id, expected_size=actual_size)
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
    planned_state = _tr()._capture_path_state(target)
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
    backup = _tr()._backup_disk_before_mutate(run_dir, target, rel, action)
    if not _tr()._path_state_matches(backup["plannedDiskState"], approved)[0]:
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
    return _tr()._verify_blob_readable(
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
    blocked_keys: set[str] = {_tr()._rel_key(r) for r in blocked_rels if r}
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
        rk = _tr()._rel_key(rel)
        if rk not in blocked_keys:
            blocked_keys.add(rk)
            blocked_raw.append(rel)

    valid_deletions: list[dict[str, Any]] = []
    for item in deletions:
        rel = item["rel"]
        disp = item["disp"]
        ok_bk, bk_reason = _tr()._validate_backup_entry(run_dir, item.get("backup"))
        if not ok_bk:
            _note_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留原文件：{disp}")
            continue
        valid_deletions.append(item)

    valid_writes: list[dict[str, Any]] = []
    for item in writes:
        rel = item["rel"]
        disp = item["disp"]
        ok_bk, bk_reason = _tr()._validate_backup_entry(run_dir, item.get("backup"))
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
            blocker = next((b for b in blocked_raw if _tr()._paths_conflict_hierarchy(rel, b)), None)
            if blocker is not None:
                _note_skip(
                    rel,
                    disp,
                    "blocked_by_preserved_path",
                    f"路径依赖未处理的保留文件（{_tr()._display_rel(root, blocker, multi_ws)}），已跳过还原：{disp}",
                )
                changed = True
                continue
            next_writes.append(item)
        valid_writes = next_writes

        next_deletions: list[dict[str, Any]] = []
        for item in valid_deletions:
            rel = item["rel"]
            disp = item["disp"]
            blocker = next((b for b in blocked_raw if _tr()._rel_key(b) == _tr()._rel_key(rel)), None)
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
        becomes_dir = any(_tr()._is_ancestor_rel(rel, w_rel) for w_rel in write_rels)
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


def _has_exact_disk_spelling(root: Path, rel: str) -> bool:
    cur = root
    for part in Path(rel).parts:
        try:
            if part not in os.listdir(_tr().io_path(cur)):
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
        if not os.path.samefile(_tr().io_path(root / a), _tr().io_path(root / b)):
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
                names = set(os.listdir(_tr().io_path(root.joinpath(*parts_a[:idx]))))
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
        safe = [rel for rel in sorted(group) if _tr()._safe_target_path(root, rel) is not None]
        visited: set[str] = set()
        for rel in safe:
            if rel in visited:
                continue
            cluster = [rel]
            visited.add(rel)
            for other in safe:
                if other not in visited and _tr()._same_volume_case_alias(root, rel, other):
                    cluster.append(other)
                    visited.add(other)
            if len(cluster) < 2:
                continue
            keeper = next((c for c in cluster if _tr()._has_exact_disk_spelling(root, c)), cluster[0])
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
            if not os.path.samefile(_tr().io_path(root / old), _tr().io_path(root / new)):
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
                names = os.listdir(_tr().io_path((root / old).parent))
            except OSError:
                names = []
            if Path(old).name in names and Path(new).name in names:
                continue
        matches[old] = new
    return matches


def _case_destination(root: Path, source: str, dest: str) -> Path:
    src = _tr()._safe_target_path(root, source)
    dst = _tr()._safe_target_path(root, dest)
    if (src is None or dst is None or source.casefold() != dest.casefold()
            or source.rpartition("/")[0] != dest.rpartition("/")[0]
            or not os.path.samefile(_tr().io_path(src), _tr().io_path(dst))):
        raise OSError("文件名或路径已改变")
    names = os.listdir(_tr().io_path(src.parent))
    if Path(source).name not in names or Path(dest).name in names:
        raise OSError("文件名或路径已改变")
    # _safe_target_path resolves the current spelling on Windows. Keep the
    # requested basename for the actual rename, including on APFS.
    return src.parent / Path(dest).name


def _case_rename_only(entry: dict[str, Any]) -> bool:
    # If the bytes or mode changed, the existing atomic writer must publish
    # them under the requested spelling in one replace, with no prior unlink.
    expected = entry["expectedPostRewindState"]
    return _tr()._path_state_matches(entry["plannedDiskState"], expected,
                               git_exec_only=bool(expected.get("gitExecOnly")))[0]
