"""Git and non-Git workspace rollback planning and blocking-parent deletion safety."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import _tr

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
    del_keys = {_tr()._rel_key(item["rel"]) for item in deletions}
    write_keys = {_tr()._rel_key(item["rel"]) for item in writes}
    blocked_keys = {_tr()._rel_key(r) for r in blocked_rels}
    partial = False
    for item in writes:
        parts = Path(item["rel"]).parts
        for depth in range(1, len(parts)):
            anc_rel = "/".join(parts[:depth])
            anc_key = _tr()._rel_key(anc_rel)
            if anc_key in del_keys or anc_key in write_keys or anc_key in blocked_keys:
                continue
            anc_target = _tr()._safe_target_path(root, anc_rel)
            if anc_target is None:
                continue
            io_anc = _tr().io_path(anc_target)
            try:
                anc_is_file = io_anc.is_file()
            except NotADirectoryError:
                anc_is_file = False
            if anc_is_file:
                disp = _tr()._display_rel(root, anc_rel, multi_ws)
                cur_state = _tr()._capture_path_state(anc_target)
                decision, msg = _tr()._evaluate_path_attribution(anc_rel, disp, cur_state, attr_ctx)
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
                    bk = _tr()._backup_approved_version(run_dir, anc_target, anc_rel, "removed", cur_state)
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

    if not _tr().io_path(root).is_dir() or not _tr()._is_git_repo_root(root):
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

    after_branch = _tr()._git_current_branch(root)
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

    rc_h, after_head_b, _ = _tr()._git_run(root, "rev-parse", "--verify", "HEAD")
    after_head = after_head_b.decode("utf-8", errors="replace").strip() if rc_h == 0 else ""

    candidates: set[str] = set(before_dirty.keys())

    if after_head != before_head:
        # 校验未处于分离头且 before_head 是 after_head 的合法祖先
        rc_sym, _, _ = _tr()._git_run(root, "symbolic-ref", "--quiet", "HEAD")
        detached = rc_sym != 0
        is_ancestor = False
        if before_head and after_head and not detached:
            rc_anc, _, _ = _tr()._git_run(root, "merge-base", "--is-ancestor", before_head, after_head)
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
        rc_d, diff_b, _ = _tr()._git_run(root, "diff", "--name-only", "-z", before_head, after_head)
        if rc_d == 0:
            for token in diff_b.split(b"\0"):
                rel = token.decode("utf-8", errors="replace").replace("\\", "/")
                if rel and not _tr()._should_ignore_rel(root, rel, is_git=True):
                    candidates.add(rel)

    rc_s, st_b, _ = _tr()._git_run(root, "status", "--porcelain=v1", "-uall", "-z")
    if rc_s == 0:
        for rel in _tr()._parse_git_status_z(st_b).keys():
            if not _tr()._should_ignore_rel(root, rel, is_git=True):
                candidates.add(rel)

    head_entries: dict[str, tuple[str, str] | None] = {}

    def head_entry(rel: str) -> tuple[str, str] | None:
        if rel not in head_entries:
            head_entries[rel] = _tr()._git_ls_tree_entry(root, before_head, rel) if before_head else None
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
    dropped_new_aliases = _tr()._drop_duplicate_new_case_aliases(
        root,
        [[rel for rel in group if rel not in before_names] for group in groups.values() if len(group) > 1],
    )
    if dropped_new_aliases:
        candidates -= dropped_new_aliases
        collisions -= dropped_new_aliases
    aliases = _tr()._case_aliases(root, before_names, dict.fromkeys(collisions - before_names.keys()))
    for rel in sorted(candidates - set(aliases.values())):
        if _tr()._should_ignore_rel(root, rel, is_git=True):
            continue
        disp = _tr()._display_rel(root, rel, multi_ws)
        target = _tr()._safe_target_path(root, rel)
        if target is None:
            skipped.append(disp)
            warnings.append(f"路径不安全或包含符号链接，已跳过：{disp}")
            blocked_rels.add(rel)
            partial = True
            continue
        cur_state = _tr()._capture_path_state(target)
        cur_exists = cur_state["kind"] == "file"
        small_raw: bytes | None = None
        if cur_exists and _tr()._normalize_rel(rel).lower() in _tr()._EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
            try:
                small_raw = _tr().io_path(target).read_bytes()
            except OSError:
                small_raw = None
        if _tr()._is_ephemeral_mcp_file(root, rel, raw=small_raw):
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
                    decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _tr()._backup_approved_version(run_dir, target, rel, "removed", cur_state)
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
                and _tr()._posix_mode_matches(target, b_mode)
                and not case_from
                and not _tr()._verified_before_differs(rel, cur_state, attr_ctx)
            ):
                continue
            decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b_info.get("blob") or "")
            ok_pre, _ = _tr()._verify_blob_readable(run_dir, blob_id, expected_size=b_info.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，已跳过：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _tr()._backup_approved_version(run_dir, target, rel, "restored", cur_state)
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
                    head_bytes = _tr()._git_read_blob_worktree_bytes(root, before_head, rel)
                    if head_bytes is None:
                        skipped.append(disp)
                        warnings.append(f"读取 Git 历史文件失败，已跳过：{disp}")
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    head_sha = _tr()._sha256_bytes(head_bytes)
                    if (
                        cur_exists
                        and cur_state.get("sha256") == head_sha
                        and _tr()._posix_mode_matches(target, target_mode, git_exec_only=True)
                        and not case_from
                        and not _tr()._verified_before_differs(rel, cur_state, attr_ctx)
                    ):
                        continue
                    decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _tr()._backup_approved_version(run_dir, target, rel, "restored", cur_state)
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
                        decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                        if decision != "allowed":
                            skipped.append(disp)
                            warnings.append(attr_msg)
                            conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                            blocked_rels.add(rel)
                            partial = True
                            continue
                        try:
                            bk = _tr()._backup_approved_version(run_dir, target, rel, "removed", cur_state)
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
                    decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
                    if decision != "allowed":
                        skipped.append(disp)
                        warnings.append(attr_msg)
                        conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                        blocked_rels.add(rel)
                        partial = True
                        continue
                    try:
                        bk = _tr()._backup_approved_version(run_dir, target, rel, "removed", cur_state)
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

    if _tr()._use_verified_before_images(writes, deletions, attr_ctx, skipped, warnings, conflicts, blocked_rels):
        partial = True

    if _tr()._ensure_blocking_parent_deletions(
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

    writes, deletions, val_partial = _tr()._validate_and_prune_plan_backups(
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

    _tr()._attach_planned_post_rewind_states(writes, deletions)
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

    if not _tr().io_path(root).is_dir():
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
    current_files, cur_truncated = _tr()._walk_fs_files(root, run_dir)
    if cp_truncated or cur_truncated:
        partial = True
        warnings.append(f"工作目录 {root.name} 文件数超过扫描上限，仅还原已记录的既有文件，不删除未纳入基线的新增文件。")

    aliases = _tr()._case_aliases(root, before_files, current_files)
    additions = set() if (cp_truncated or cur_truncated) else current_files.keys() - set(aliases.values())
    all_rels = sorted(before_files.keys() | additions)
    for rel in all_rels:
        if _tr()._should_ignore_rel(root, rel, is_git=False):
            continue
        disp = _tr()._display_rel(root, rel, multi_ws)
        target = _tr()._safe_target_path(root, rel)
        if target is None:
            skipped.append(disp)
            warnings.append(f"路径不安全或包含符号链接，已跳过：{disp}")
            blocked_rels.add(rel)
            partial = True
            continue
        in_before = rel in before_files
        cur_state = _tr()._capture_path_state(target)
        case_from = aliases.get(rel)
        in_now = (case_from or rel) in current_files and cur_state["kind"] == "file"

        if in_before and in_now:
            b = before_files[rel]
            if b.get("skipped"):
                try:
                    st = _tr().io_path(target).stat()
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
            if _tr()._normalize_rel(rel).lower() in _tr()._EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
                try:
                    small_raw = _tr().io_path(target).read_bytes()
                except OSError:
                    small_raw = None
            if _tr()._is_ephemeral_mcp_file(root, rel, raw=small_raw):
                continue
            b_mode = b.get("mode")
            unchanged = cur_state.get("sha256") == b.get("sha256") and _tr()._posix_mode_matches(target, b_mode)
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
            elif unchanged and not _tr()._verified_before_differs(rel, cur_state, attr_ctx):
                continue
            decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b.get("blob") or "")
            ok_pre, _ = _tr()._verify_blob_readable(run_dir, blob_id, expected_size=b.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，已跳过：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _tr()._backup_approved_version(run_dir, target, rel, "restored", cur_state)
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
            decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            blob_id = str(b.get("blob") or "")
            ok_pre, _ = _tr()._verify_blob_readable(run_dir, blob_id, expected_size=b.get("size"))
            if not ok_pre:
                skipped.append(disp)
                warnings.append(f"缺少回滚前快照数据，无法恢复：{disp}")
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _tr()._backup_approved_version(run_dir, target, rel, "restored", cur_state)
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
            if _tr()._normalize_rel(rel).lower() in _tr()._EPHEMERAL_MCP_PATHS and int(cur_state.get("size") or 0) <= 64 * 1024:
                try:
                    small_raw = _tr().io_path(target).read_bytes()
                except OSError:
                    small_raw = None
            if _tr()._is_ephemeral_mcp_file(root, rel, raw=small_raw):
                continue
            decision, attr_msg = _tr()._evaluate_path_attribution(rel, disp, cur_state, attr_ctx)
            if decision != "allowed":
                skipped.append(disp)
                warnings.append(attr_msg)
                conflicts.append({"path": disp, "rel": rel, "reason": decision, "detail": attr_msg})
                blocked_rels.add(rel)
                partial = True
                continue
            try:
                bk = _tr()._backup_approved_version(run_dir, target, rel, "removed", cur_state)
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

    if _tr()._use_verified_before_images(writes, deletions, attr_ctx, skipped, warnings, conflicts, blocked_rels):
        partial = True

    if _tr()._ensure_blocking_parent_deletions(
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

    writes, deletions, val_partial = _tr()._validate_and_prune_plan_backups(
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

    _tr()._attach_planned_post_rewind_states(writes, deletions)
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
