"""Turn write attribution evidence collection and cross-session shared-workspace verification."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from . import _tr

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
        root_res = _tr().resolve_path(root)
    except OSError:
        root_res = root
    p = Path(s)
    if p.is_absolute():
        try:
            relative = _tr().resolve_path(p).relative_to(root_res)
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
    norm = _tr()._normalize_rel(s)
    if not norm or norm == "." or norm.startswith("../") or "/../" in norm:
        return ""
    if any(part in ("..", "") for part in Path(norm).parts):
        return ""
    return norm


def _extract_tool_event_paths(
    root: Path, row: dict[str, Any], *, allow_relative: bool = True,
) -> tuple[list[str], list[tuple[str, str]], bool]:
    """从单条 `act == 'tool'` 事件提取明确写入/删除/重命名的相对路径；返回 `(paths, rename_pairs, is_shell)`。"""
    tname = _tr()._normalize_tool_id(str(row.get("tool") or ""))
    kind = str(row.get("kind") or "").strip().lower()
    if tname in _tr()._ATTRIBUTION_SHELL_TOOLS:
        return [], [], True

    is_rename = tname in _tr()._ATTRIBUTION_RENAME_TOOLS
    is_delete = tname in _tr()._ATTRIBUTION_DELETE_TOOLS
    is_write = (tname in _tr()._ATTRIBUTION_WRITE_TOOLS) or (kind == "edit")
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
        for k in _tr()._TOOL_OLD_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                old_val = v.strip()
                raw_paths.append(old_val)
                break
        for k in _tr()._TOOL_NEW_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                new_val = v.strip()
                raw_paths.append(new_val)
                break
        if old_val and new_val:
            old_rel = _tr()._resolve_rel_under_root(root, old_val)
            new_rel = _tr()._resolve_rel_under_root(root, new_val)
            if old_rel and new_rel:
                rename_pairs.append((old_rel, new_rel))
        for k in _tr()._TOOL_SINGLE_PATH_KEYS:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                raw_paths.append(v.strip())

    _collect_from_mapping(args)
    for lk in _tr()._TOOL_LIST_KEYS:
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
                    old_rel = _tr()._resolve_rel_under_root(root, last_update)
                    new_rel = _tr()._resolve_rel_under_root(root, m_mov.group(1).strip())
                    if old_rel and new_rel:
                        rename_pairs.append((old_rel, new_rel))
            for m in _tr()._TOOL_PATCH_PATH_RE.finditer(raw_p):
                cand = m.group(1).strip()
                if cand and cand != "/dev/null":
                    raw_paths.append(cand)

    resolved: list[str] = []
    seen: set[str] = set()
    for raw in raw_paths:
        if not allow_relative and not Path(raw).is_absolute():
            continue
        rel = _tr()._resolve_rel_under_root(root, raw)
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
    if events_path is None or not _tr().io_path(events_path).is_file():
        return result

    rid = str(run_id or "").strip()
    lines = _tr()._scan_event_lines(events_path)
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
        paths, renames, _ = _tr()._extract_tool_event_paths(
            root, row, allow_relative=bool(resource_id) or not multi_root,
        )
        for rel in paths:
            rk = rel.casefold() if case_insensitive else rel
            result["attributedPaths"].add(rk)
            result["explicitAfterHashes"].pop(rk, None)
            result["explicitDeletes"].discard(rk)
            if (_tr()._normalize_tool_id(row.get("tool")) in _tr()._ATTRIBUTION_DELETE_TOOLS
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

    from .. import change_history as _CH_ATTR

    # A relative filename in a tool call belongs to one resource. In a project
    # with several checkouts it is ambiguous without a resource or absolute path.
    thread_data = thread or {}
    resources = [thread_data.get("workResource")]
    snapshot = thread_data.get("resourceSnapshot")
    if isinstance(snapshot, dict):
        resources.extend(snapshot.get("resources") or [])
    if effective_cid and thread_data.get("projectId"):
        from .. import projects
        try:
            resources.extend(projects.scope(effective_cid).get("resources") or [])
        except (OSError, _tr().W.Problem):
            pass
    root_key = _CH_ATTR._canonical_resource_key(root)
    resource_ids = {
        str(res["id"]) for res in resources
        if isinstance(res, dict) and res.get("id")
        and _CH_ATTR._canonical_resource_key(res.get("path")) == root_key
    }
    case_insensitive = _CH_ATTR._path_is_case_insensitive(root)
    tool_info = _tr()._collect_turn_tool_evidence(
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
        "isCliTurn": bool(tool_info.get("isCliTurn") or _tr()._thread_is_cli_bound(thread)),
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
    from .. import change_history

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
        except (_tr().W.Problem, OSError, KeyError):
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
