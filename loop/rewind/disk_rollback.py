"""Two-phase disk rollback execution and multi-workspace rollback orchestration."""

from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any

from . import _tr

def _dir_has_unexpected_files(root: Path, dir_target: Path, allowed_delete_keys: set[str]) -> list[str]:
    """检查待替换为普通文件的目录中是否存在不在计划删除集合内的额外文件。"""
    unexpected: list[str] = []
    if not _tr().io_path(dir_target).is_dir() or _tr()._is_link_or_junction(dir_target):
        return unexpected
    root_res = _tr().resolve_path(root)
    for base, dirs, names in os.walk(str(dir_target), followlinks=False):
        base_p = Path(base)
        for dname in list(dirs):
            full_d = base_p / dname
            if _tr()._is_link_or_junction(full_d):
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
            if _tr()._rel_key(rel) not in allowed_delete_keys:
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
    lock_path = _tr().W.writer_lock_path(root, canonical=True)
    with _tr().FileLock(lock_path, timeout=5.0) as locked:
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
            target = _tr()._safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过删除：{disp}")
                commit_blocked.add(rel)
                continue
            ok_bk, bk_reason = _tr()._validate_backup_entry(run_dir, item.get("backup"))
            if not ok_bk:
                _record_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留当前文件：{disp}")
                commit_blocked.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _tr()._capture_path_state(target)
                matched, mismatch_reason = _tr()._path_state_matches(cur_state, planned_state)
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

        del_keys_now = {_tr()._rel_key(it["rel"]) for it in verified_deletions}
        verified_writes: list[dict[str, Any]] = []
        for item in raw_writes:
            rel = item["rel"]
            disp = item["disp"]
            target = _tr()._safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过还原：{disp}")
                commit_blocked.add(rel)
                continue
            ok_bk, bk_reason = _tr()._validate_backup_entry(run_dir, item.get("backup"))
            if not ok_bk:
                _record_skip(rel, disp, f"backup_unavailable:{bk_reason}", f"备份不可用（{bk_reason}），已保留当前文件：{disp}")
                commit_blocked.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _tr()._capture_path_state(target)
                matched, mismatch_reason = _tr()._path_state_matches(cur_state, planned_state)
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
                    extra_in_dir = _tr()._dir_has_unexpected_files(root, target, del_keys_now)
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
            verified_writes, verified_deletions, prune_partial = _tr()._validate_and_prune_plan_backups(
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
            target = _tr()._safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过删除：{disp}")
                failed_during_exec.add(rel)
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _tr()._capture_path_state(target)
                matched, mismatch_reason = _tr()._path_state_matches(cur_state, planned_state)
                if not matched:
                    _record_skip(
                        rel,
                        disp,
                        f"changed_mid_exec:{mismatch_reason}",
                        f"删除前检测到文件已被外部修改，已保留当前内容：{disp}",
                    )
                    failed_during_exec.add(rel)
                    continue
            io_t = _tr().io_path(target)
            if not io_t.is_file():
                continue
            try:
                io_t.unlink()
                _tr()._prune_empty_parents(target, root)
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
            blocker = next((f for f in failed_during_exec if _tr()._paths_conflict_hierarchy(rel, f)), None)
            if blocker is not None:
                _record_skip(
                    rel,
                    disp,
                    "blocked_by_failed_delete",
                    f"前置路径未清理（{_tr()._display_rel(root, blocker, multi_ws)}），已跳过还原：{disp}",
                )
                continue
            target = _tr()._safe_target_path(root, rel)
            if target is None:
                _record_skip(rel, disp, "unsafe_path", f"路径不安全或包含符号链接，已跳过还原：{disp}")
                continue
            planned_state = item.get("plannedDiskState") or (item.get("backup") or {}).get("plannedDiskState")
            if isinstance(planned_state, dict):
                cur_state = _tr()._capture_path_state(target)
                ancestor_deleted = any(_tr()._is_ancestor_rel(d, rel) for d in deleted_rels_executed)
                was_dir_cleared = planned_state.get("kind") == "dir" and cur_state.get("kind") in {"absent", "dir"}
                if not ancestor_deleted and not was_dir_cleared:
                    matched, mismatch_reason = _tr()._path_state_matches(cur_state, planned_state)
                    if not matched:
                        _record_skip(
                            rel,
                            disp,
                            f"changed_mid_exec:{mismatch_reason}",
                            f"写入前检测到文件已被外部修改，已保留当前内容：{disp}",
                        )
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
                    _record_skip(rel, disp, "dir_not_empty", f"同名目录非空，无法还原为文件 {disp}：{exc}")
                    continue
            try:
                case_from = item["backup"].get("caseFrom")
                if case_from:
                    target = _tr()._case_destination(root, case_from, rel)
                if case_from and _tr()._case_rename_only(item["backup"]):
                    os.rename(_tr().io_path(root / case_from), _tr().io_path(target))
                elif item.get("desiredBytes") is not None:
                    _tr()._atomic_write_bytes(target, item["desiredBytes"], mode=item.get("mode"))
                elif item.get("blob"):
                    _tr()._atomic_write_from_blob(
                        run_dir,
                        str(item["blob"]),
                        target,
                        mode=item.get("mode"),
                        expected_size=item.get("expectedSize"),
                    )
                elif item.get("fromGitHead"):
                    desired = _tr()._git_read_blob_worktree_bytes(root, str(item["fromGitHead"]), rel)
                    if desired is None:
                        _record_skip(rel, disp, "missing_git_blob", f"缺少回滚前 Git 快照数据，已跳过：{disp}")
                        continue
                    _tr()._atomic_write_bytes(target, desired, mode=item.get("mode"))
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
            target = _tr()._safe_target_path(root, rel)
            if target is None or not _tr()._path_state_matches(
                _tr()._capture_path_state(target), expected, git_exec_only=bool(entry.get("gitExecOnly"))
            )[0]:
                partial = True
                disp = _tr()._display_rel(root, rel, multi_ws)
                msg = f"撤回执行后文件已发生变化，已保留当前内容：{disp}"
                warnings.append(msg)
                conflicts.append({"path": disp, "rel": rel, "reason": "changed_after_write", "detail": msg})

    if plan.get("mode") == "git":
        try:
            _tr().W._invalidate_git_changes_cache({"path": str(root)})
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
        attr_ctx = _tr()._build_workspace_attribution_context(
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
            plan = _tr()._plan_git_workspace_rollback(run_dir, ws_cp, multi_ws=multi_ws, attr_ctx=attr_ctx)
        else:
            plan = _tr()._plan_fs_workspace_rollback(run_dir, ws_cp, multi_ws=multi_ws, attr_ctx=attr_ctx)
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
        res = _tr()._execute_workspace_plan(run_dir, plan)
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
    plans, early_summary, _ = _tr()._plan_workspaces_rollback(run_dir, checkpoint, restore_files=restore_files)
    return _tr()._execute_workspaces_rollback(run_dir, plans, early_summary)
