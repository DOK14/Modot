"""Undo-of-rewind route handler, legacy post-rewind reconstruction, retryable partial undo, and conversation restoration."""

from __future__ import annotations

from contextlib import ExitStack
import copy
import json
import os
from pathlib import Path
import time
from typing import Any

from . import _tr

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
        and _tr()._is_ancestor_rel(rel, str(other.get("rel") or ""))
        for other in ws_entries
    )
    if action == "removed":
        if has_restored_descendant:
            return {"exists": True, "kind": "dir", "sha256": None, "size": 0, "mode": None}
        return {"exists": False, "kind": "absent", "sha256": None, "size": 0, "mode": None}

    if action == "restored" and isinstance(checkpoint, dict):
        try:
            root_key = _tr()._path_dedup_key(_tr().resolve_path(root))
        except OSError:
            root_key = _tr()._path_dedup_key(root)
        ws_cp = None
        for cand in checkpoint.get("workspaces") or ():
            if not isinstance(cand, dict) or not cand.get("root"):
                continue
            try:
                ck = _tr()._path_dedup_key(_tr().resolve_path(Path(str(cand["root"]))))
            except OSError:
                ck = _tr()._path_dedup_key(str(cand["root"]))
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
                    ls_entry = _tr()._git_ls_tree_entry(root, before_head, rel)
                    if ls_entry is not None and ls_entry[1] == "blob" and ls_entry[0] in ("100644", "100755"):
                        head_bytes = _tr()._git_read_blob_worktree_bytes(root, before_head, rel)
                        if head_bytes is not None:
                            return {
                                "exists": True,
                                "kind": "file",
                                "sha256": _tr()._sha256_bytes(head_bytes),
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
        return _tr()._path_state_matches(cur_state, pre_state)[0]
    planned_disk = entry.get("plannedDiskState")
    if isinstance(planned_disk, dict):
        return _tr()._path_state_matches(cur_state, planned_disk)[0]
    return _tr()._path_state_matches(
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
            raw = _tr().io_path(backup_dir / name).read_bytes()
            digest = (manifest.get("backupHashes") or {}).get(name)
            if digest and _tr()._sha256_bytes(raw) != digest:
                raise OSError("备份内容校验失败")
            if name == "events.jsonl" and len(raw) <= int(manifest.get("cutOffset") or 0):
                raise OSError("缺少被撤回的会话记录")
        except OSError as exc:
            raise _tr().W.Problem("rewind_undo_backup_missing", f"无法使用撤回备份 {name}，已保留当前记录与文件：{exc}", 409) from exc
        blobs[name] = raw
    return blobs


def _restore_undo_conversation(cid: str, run_dir: Path, manifest: dict[str, Any],
                               backups: dict[str, bytes], expected_gen: str) -> dict[str, Any]:
    try:
        from .. import cli_warm_pool as _CWP

        _CWP.close_conversation_everywhere(cid, graceful=False)
    except Exception:
        pass

    # 1. 恢复 events.jsonl（Windows 读句柄占锁时自动降级就地恢复），失败则不改动磁盘
    events_path = run_dir / "events.jsonl"
    restore_events_bytes = backups.get("events.jsonl", b"")
    try:
        with _tr().FileLock(run_dir / "events.lock"):
            _tr()._write_events_bytes_safe(events_path, restore_events_bytes, is_truncate=False)
    except OSError as exc:
        raise _tr().W.Problem(
            "events_locked",
            f"会话日志正被其他进程独占锁定，未修改任何磁盘文件，请稍后重试（{exc}）",
            409,
        ) from exc

    _, restored_total, restored_meta = _tr().EI.page(events_path, limit=1, tail=True, background_verify=False)
    _tr().EI.count_snapshot(events_path)
    restored_generation = str(restored_meta.get("generation") or "empty")
    restored_events_size = int(_tr().io_path(events_path).stat().st_size) if _tr().io_path(events_path).is_file() else 0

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
    _tr()._sync_downstream_fork_generations(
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

    with _tr().FileLock(run_dir / "runtime.lock"), _tr().FileLock(run_dir / "state.lock"):
        for name in ("session.json", "runtime.json", "task.md"):
            if name in backups:
                _tr()._atomic_write_bytes(run_dir / name, backups[name])
            elif name != "task.md":
                _tr().io_path(run_dir / name).unlink(missing_ok=True)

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

    _tr().W.change_registry(_restore_thread_meta)
    return event_state


def undo_route(thread: dict[str, Any], body: Any, sv: Any) -> tuple[int, dict[str, Any]]:
    _tr()._assert_rewind_allowed(thread)
    if not isinstance(body, dict):
        raise _tr().W.Problem("invalid_arguments", "撤销撤回请求体必须是 JSON 对象")
    rewind_id = str(body.get("rewindId") or "").strip()
    if not _tr()._HEX_ID_RE.fullmatch(rewind_id):
        raise _tr().W.Problem("invalid_arguments", "请提供合法的 rewindId")

    cid = thread["id"]
    run_dir = sv._resolve_sid(cid) if sv is not None and hasattr(sv, "_resolve_sid") else None
    if run_dir is None or not _tr().io_path(Path(run_dir)).is_dir():
        raise _tr().W.Problem("not_found", "会话运行目录不存在", 404)
    run_dir = Path(run_dir)

    if _tr()._is_run_active(run_dir, sv):
        raise _tr().W.Problem("rewind_undo_expired", "会话正在运行，无法撤销撤回", 409)

    with _tr()._session_launch_lock(run_dir) as admitted:
        if not admitted:
            raise _tr().W.Problem("launch_busy", "会话正在启动，请稍后重试", 409)
        if _tr()._is_run_active(run_dir, sv):
            raise _tr().W.Problem("rewind_undo_expired", "会话正在运行，无法撤销撤回", 409)

        with _tr().FileLock(run_dir / "rewind.lock"):
            fresh_thread = (_tr().W.registry().get("threads") or {}).get(cid)
            if not isinstance(fresh_thread, dict):
                raise _tr().W.Problem("not_found", "对话不存在", 404)
            if fresh_thread.get("deletionPending"):
                raise _tr().W.Problem("archive_cleanup_pending", "会话正在删除，无法撤销撤回", 409)
            _tr()._assert_rewind_allowed(fresh_thread)

            backup_dir = _tr()._backups_dir(run_dir) / rewind_id
            manifest_path = backup_dir / "manifest.json"
            if not _tr().io_path(manifest_path).is_file():
                raise _tr().W.Problem("rewind_backup_not_found", "未找到对应的撤回备份或已过期", 404)
            try:
                manifest = json.loads(_tr().read_text(manifest_path))
            except Exception as exc:
                raise _tr().W.Problem("rewind_backup_corrupt", f"撤回备份损坏：{exc}", 409) from exc

            if not isinstance(manifest, dict) or manifest.get("undone") is True:
                raise _tr().W.Problem("rewind_undo_expired", "此次撤回已被撤销或已过期", 409)

            manifest_status = str(manifest.get("status") or "committed")
            progress = manifest.get("undoProgress") or {}
            backups = {} if progress else _tr()._read_undo_backups(backup_dir, manifest)
            events_path = run_dir / "events.jsonl"
            if manifest_status == "preparing":
                original = backups.get("events.jsonl")
                actual = _tr().io_path(events_path).read_bytes() if _tr().io_path(events_path).is_file() else None
                cut = manifest.get("cutOffset")
                if original is not None and actual != original:
                    if not isinstance(cut, int) or cut < 0 or actual != original[:cut]:
                        raise _tr().W.Problem("rewind_undo_expired", "会话日志与撤回截断点不一致，已保留当前记录", 409)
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

            if _tr().OPS.waiting_inputs(run_dir):
                raise _tr().W.Problem("rewind_undo_expired", "会话已产生新的排队消息，此次撤回无法撤销", 409)

            if _tr().io_path(events_path).is_file():
                _, cur_total, cur_meta = _tr().EI.page(events_path, limit=1, tail=True, background_verify=False)
                cur_generation = str(cur_meta.get("generation") or "empty")
                cur_size = int(_tr().io_path(events_path).stat().st_size)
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
                raise _tr().W.Problem(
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
            checkpoint = _tr().load_turn_checkpoint(run_dir, rewound_run_id) if rewound_run_id else None

            # 0. 在恢复任何事件或文件前，按规范路径排序获取每检出目录短锁，并完成完整备份与文件冲突预检！
            lock_roots: list[Path] = []
            seen_lock_keys: set[str] = set()
            for ws_rec in ws_changes:
                raw_root = str(ws_rec.get("root") or "").strip()
                if not raw_root:
                    continue
                r_path = Path(raw_root)
                try:
                    rk = _tr()._path_dedup_key(_tr().resolve_path(r_path))
                except OSError:
                    rk = _tr()._path_dedup_key(r_path)
                if rk not in seen_lock_keys:
                    seen_lock_keys.add(rk)
                    lock_roots.append(r_path)
            lock_roots.sort(key=lambda p: _tr()._path_dedup_key(p))

            with ExitStack() as ws_locks:
                for l_root in lock_roots:
                    if _tr().io_path(l_root).is_dir():
                        fl = _tr().FileLock(_tr().W.writer_lock_path(l_root, canonical=True), timeout=5.0)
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
                    if not root or not _tr().io_path(root).is_dir():
                        file_conflicts.append({
                            "path": str(root),
                            "rel": "",
                            "root": str(root),
                            "reason": "workspace_missing",
                            "detail": f"原工作区目录不存在，无法核对并恢复文件：{root}",
                        })
                        continue

                    to_delete_keys = {
                        _tr()._rel_key(str(e["rel"]))
                        for e in entries
                        if not e.get("existedBeforeRollback")
                    }
                    ws_ops: list[dict[str, Any]] = []
                    for entry in entries:
                        rel = str(entry["rel"])
                        disp = _tr()._display_rel(root, rel, multi_ws)
                        target = _tr()._safe_target_path(root, rel)
                        if target is None:
                            file_conflicts.append({
                                "path": disp,
                                "rel": rel,
                                "root": str(root),
                                "reason": "unsafe_path",
                                "detail": f"路径不安全或包含符号链接，无法恢复：{disp}",
                            })
                            continue

                        cur_state = _tr()._capture_path_state(target)
                        case_from = entry.get("caseFrom")
                        if case_from:
                            try:
                                names = os.listdir(_tr().io_path(target.parent))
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
                        if not case_from and (is_interrupted or progress) and _tr()._entry_matches_pre_rollback_state(entry, cur_state):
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
                            ok_bk, bk_reason = _tr()._validate_backup_entry(run_dir, entry)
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
                            expected_post = _tr()._reconstruct_legacy_post_rewind_state(root, entry, entries, checkpoint)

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
                        matched, mismatch_reason = _tr()._path_state_matches(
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
                            extra_files = _tr()._dir_has_unexpected_files(root, target, to_delete_keys)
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
                    progress = _tr()._restore_undo_conversation(cid, run_dir, manifest, backups, cur_generation)
                    if ws_changes:
                        progress["pending"] = ws_changes
                        manifest["undoProgress"] = progress
                        _tr().atomic_json(manifest_path, manifest)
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
                        target = _tr()._safe_target_path(root, rel)
                        if target is None:
                            msg = f"路径不安全，已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "unsafe_path", "detail": msg})
                            failed_deletes_in_undo.add(rel)
                            continue
                        exp_post = op.get("expectedPost")
                        if isinstance(exp_post, dict):
                            cur_now = _tr()._capture_path_state(target)
                            ok_now, mm = _tr()._path_state_matches(cur_now, exp_post, git_exec_only=bool(op.get("gitExecOnly")))
                            if not ok_now:
                                msg = f"恢复中途检测到文件已被修改（{mm}），已保留当前文件：{disp}"
                                warnings.append(msg)
                                mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": f"changed_mid_undo:{mm}", "detail": msg})
                                failed_deletes_in_undo.add(rel)
                                continue
                        io_t = _tr().io_path(target)
                        if io_t.is_file():
                            try:
                                io_t.unlink()
                                _tr()._prune_empty_parents(target, root)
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
                        blocker = next((f for f in failed_deletes_in_undo if _tr()._paths_conflict_hierarchy(rel, f)), None)
                        if blocker is not None:
                            msg = f"前置路径未清理（{_tr()._display_rel(root, blocker, multi_ws)}），已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "blocked_by_conflict", "detail": msg})
                            continue
                        target = _tr()._safe_target_path(root, rel)
                        if target is None:
                            msg = f"路径不安全，已跳过恢复：{disp}"
                            warnings.append(msg)
                            mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": "unsafe_path", "detail": msg})
                            continue
                        exp_post = op.get("expectedPost")
                        if isinstance(exp_post, dict):
                            cur_now = _tr()._capture_path_state(target)
                            phase1_cleared = (
                                any(_tr()._is_ancestor_rel(d, rel) for d in deleted_in_undo)
                                or any(_tr()._is_ancestor_rel(rel, d) for d in deleted_in_undo)
                            )
                            if not phase1_cleared:
                                ok_now, mm = _tr()._path_state_matches(cur_now, exp_post, git_exec_only=bool(op.get("gitExecOnly")))
                                if not ok_now:
                                    msg = f"恢复中途检测到文件已被修改（{mm}），已保留当前文件：{disp}"
                                    warnings.append(msg)
                                    mid_conflicts.append({"path": disp, "rel": rel, "root": str(root), "reason": f"changed_mid_undo:{mm}", "detail": msg})
                                    continue
                        io_t = _tr().io_path(target)
                        try:
                            is_dir_now = io_t.is_dir()
                        except NotADirectoryError:
                            is_dir_now = False
                        if is_dir_now and not _tr()._is_link_or_junction(target):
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
                                target = _tr()._case_destination(root, rel, case_from)
                            if case_from and _tr()._case_rename_only(entry):
                                os.rename(_tr().io_path(root / rel), _tr().io_path(target))
                            else:
                                _tr()._atomic_write_from_blob(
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
                        _tr().W._invalidate_git_changes_cache({"path": str(root)})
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
                    from .. import change_history as _CH_UNDO

                    undone_effect = _CH_UNDO.mark_rewind_undone(
                        cid,
                        rewind_id,
                        failed_paths=failed_undo_paths,
                        undone_at=undone_now,
                    )
                    _tr()._mark_rewind_journal_undone(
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
                        _tr()._refresh_thread_diff_summary(cid, git_ws)

                # 5. 同步刷新 会话记录.md
                _tr()._sync_conversation_record_safe(run_dir)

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
                _tr().atomic_json(manifest_path, manifest)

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
