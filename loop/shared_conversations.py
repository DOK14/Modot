"""Project conversations can query posted dialogue. Only inherited history is frozen."""
# 主要引用方包括 `workbench.py` 和 `tools.py`。
import json
from datetime import datetime

from . import context_archive, event_index, projects, runtime, workbench as W
from .code_service import RuntimeView
from .conversation_record import timeline_events
from .evidence_redaction import redact


def _ordinary(thread):
    return bool(thread and thread.get("projectless") and not thread.get("readonlyEvidence")
                and not thread.get("subtaskOf"))


def _denied():
    raise W.Problem("conversation_not_shared", "当前范围没有这条公开会话", 403)


def _reader(data, ident):
    thread = data["threads"].get(ident)
    if not _ordinary(thread):
        _denied()
    project_id = thread.get("projectId")
    if project_id:
        project = data.get("projects", {}).get(project_id)
        if not project or project.get("removed"):
            _denied()
    return thread


def _direct_branch(parent, child):
    origin = child.get("forkOf") or {}
    return origin.get("conversationId") == parent["id"] and origin.get("projectId") == parent.get("projectId")


def _relation(reader, source):
    if not _ordinary(source) or source["id"] == reader["id"] or source.get("projectId") != reader.get("projectId"):
        return None
    if _direct_branch(reader, source):
        return "branch"
    if reader.get("projectId"):
        return "source" if _direct_branch(source, reader) else "peer"
    return None


def _pair(reader_id, source_id, *, inherited):
    if source_id == reader_id:
        # The owner's full history has its own permission-checked read path.
        _denied()
    data = W.registry()
    reader = _reader(data, reader_id)
    project = reader.get("projectId")
    source = data["threads"].get(source_id)
    if not _ordinary(source) or source.get("projectId") != project:
        _denied()
    # 显式查询按当前关系读已发布的问答。无项目时只额外开放自己直接创建的分支。
    if not inherited and _relation(reader, source):
        return source, None
    ancestor = reader
    visited = {reader_id}
    while origin := ancestor.get("forkOf"):
        ident = origin["conversationId"]
        ancestor = data["threads"].get(ident)
        if (ident in visited or not _ordinary(ancestor) or origin.get("projectId") != project
                or ancestor.get("projectId") != project):
            if ident == source_id:
                _denied()
            break
        if ident == source_id:
            return source, origin
        visited.add(ident)
    _denied()


def _directory(ident):
    directory = RuntimeView()._resolve_sid(ident)
    if directory is None:
        raise W.Problem("history_missing", "原对话记录已不可读", 410)
    return directory


def receipt_source(reader_id, conversation_id):
    """原始动作只在同项目普通会话之间共享，分支的公开问答关系本身不授予此能力。"""
    if not isinstance(conversation_id, str):
        _denied()
    source, _ = _pair(reader_id, conversation_id, inherited=False)
    if not source.get("projectId"):
        _denied()
    return source


def check_list_receipt(ident, rows, reader_id):
    """已保存的列表保留原顺序与标题，逐条核对今天还能否看见这条会话。"""
    data = W.registry()
    owner = _reader(data, ident)
    viewer = _reader(data, reader_id) if reader_id else owner
    for row in rows:
        target = data["threads"].get(row["id"])
        if not _relation(owner, target) or (row["id"] != viewer["id"] and not _relation(viewer, target)):
            _denied()


def check_query_receipt(ident, args, reader_id, *, progress):
    """公开问答只看会话关系。含检出路径的快照沿用实时进度的目录范围。"""
    source_id = args.get("conversation_id")
    inherited = source_id is None
    if inherited:
        source_id = (projects.conversation(ident).get("forkOf") or {}).get("conversationId")
    _pair(ident, source_id, inherited=inherited)
    if reader_id and reader_id != source_id:
        receipt_source(reader_id, source_id)
    primary = progress.get("checkout")
    required = {item["repositoryId"] for item in progress.get("additionalCheckouts", [])}
    if not primary and not required:
        return
    scope, visible = _shared_checkouts(ident, source_id)
    if primary:
        # 早期进度只记录主仓，没有单列仓库编号。
        required.add(primary.get("repositoryId", scope.get("folderResourceId")))
    authorized = visible.keys()
    if reader_id:
        _, viewer = _shared_checkouts(reader_id, source_id)
        authorized = authorized & viewer.keys()
    if not required <= authorized:
        raise W.Problem("resource_denied", "这份进度回执包含当前不可读的工作目录信息", 403)


def create(source_id, sv, body=None, *, title=None):
    parent = _reader(W.registry(), source_id)
    if parent.get("archived"):
        _denied()
    project = parent.get("projectId")
    payload = body if isinstance(body, dict) else {}
    position = payload.get("position")
    expected_generation = payload.get("generation")
    path = _directory(source_id) / "events.jsonl"
    if position is None:
        rows, _, meta = event_index.page(path, tail=True, limit=1, background_verify=False)
        if meta.get("catchingUp"):
            raise W.Problem("history_indexing", "历史正在建立索引，请稍后再创建分支", 425)
        last = rows[-1] if rows else {}
    else:
        if type(position) is not int or position < 0:
            raise W.Problem("invalid_cursor", "分支起点位置无效")
        if expected_generation is not None and not isinstance(expected_generation, str):
            raise W.Problem("invalid_cursor", "分支版本标识无效")
        rows, _, meta = event_index.page(path, after_position=position - 1, limit=1, background_verify=False)
        if meta.get("catchingUp"):
            raise W.Problem("history_indexing", "历史正在建立索引，请稍后再创建分支", 425)
        if expected_generation is not None and expected_generation != meta["generation"]:
            raise W.Problem("history_changed", "源记录已变化，请刷新后重试", 409)
        if not rows or rows[0].get("sourceOffset") != position:
            raise W.Problem("invalid_cursor", "未找到该消息对应的分支起点", 409)
        last = rows[0]
    origin = dict(conversationId=source_id, title=redact(parent["title"]), projectId=project,
                  generation=meta["generation"], before=last.get("sourceOffset", -1) + 1,
                  seq=last.get("seq", 0))
    return W.conversation_route("POST", ["conversations", "threads"], {},
                                dict(title=title or ("分支 · " + parent["title"])[:100], projectId=project,
                                     workFolder=not project), sv, fork_origin=origin)


def assign(source_id, args, sv, validate_live):
    """Start an ordinary, user-accessible branch through the same fork and send routes."""
    from . import project_download

    if set(args) != {"title", "task"} or not all(isinstance(v, str) and v.strip() for v in args.values()):
        raise W.Problem("invalid_arguments", "请提供分支标题和要交给分支的任务")
    title = args["title"].strip()
    if len(title) > 100:
        raise W.Problem("invalid_arguments", "分支标题请控制在 100 字以内")
    with W._lock:
        validate_live()
        thread = _reader(W.registry(), source_id)
        if not project_download.accepts_thread(thread):
            raise W.Problem("branch_assignment", "请从普通会话派发分支任务", 403)
        code, child = create(source_id, sv, title=title)
        if code != 200:
            return dict(child, ok=False)
        ident = child["id"]
        # 若首问启动失败，仍交回已建好的会话，避免把“建好了”误报成“在运行”。
        try:
            validate_live()
            code, launch = W.conversation_route("POST", ["conversations", "threads", ident, "send"],
                                                {}, {"text": args["task"]}, sv)
        except W.Problem as exc:
            code, launch = exc.status, dict(code=exc.code, error=exc.message)
        if code != 200:
            return dict(launch, ok=False, conversationId=ident, title=title, started=False)
        return dict(ok=True, started=True, conversationId=ident, title=title, runId=launch.get("runId"))


def list_threads(reader_id, query="", after=""):
    if not isinstance(query, str) or len(query) > 140 or not isinstance(after, str) or len(after) > 100:
        raise W.Problem("invalid_cursor", "会话查找条件无效")
    data = W.registry()
    reader = _reader(data, reader_id)
    found = sorted((t for t in data["threads"].values()
                    if _relation(reader, t)
                    and t["id"] > after and query.casefold() in t["title"].casefold()), key=lambda t:t["id"])
    result = []
    for thread in found[:12]:
        directory = RuntimeView()._resolve_sid(thread["id"])
        status = runtime.status(directory) if directory else {}
        result.append(dict(id=thread["id"], title=redact(thread["title"]), state=status.get("state", "unknown"),
                           relation=_relation(reader, thread), active=bool(status.get("active")),
                           archived=bool(thread.get("archived"))))
    latest = W.registry()
    current_reader = _reader(latest, reader_id)
    if current_reader.get("projectId") != reader.get("projectId"):
        _denied()
    visible = [row for row in result if _relation(current_reader, latest["threads"].get(row["id"])) == row["relation"]]
    return dict(ok=True, conversations=visible, checkedAt=_checked_at(),
                nextAfter=result[-1]["id"] if len(found) > 12 else None)


def _checked_at():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _recent_writes(source_id, run, checkouts):
    """一次查本轮已核实的文件写入，再按实际检出分组。普通文件夹也能核对，不用搜索目录。"""
    from . import change_history

    if not run:
        return
    with change_history.database() as db:
        rows = db.execute("""
            SELECT json_extract(c.data,'$.resourceId'), json_extract(c.data,'$.resourcePath'),
                   json_extract(f.value,'$.path'), json_extract(f.value,'$.status'), json_extract(c.data,'$.finished')
            FROM changes c, json_each(c.data,'$.files') f
            WHERE c.thread=? AND json_extract(c.data,'$.source.runId')=?
              AND json_extract(f.value,'$.attribution')='verified_file_write'
            ORDER BY c.seq DESC
        """, (source_id, run))
        for rid, directory, path, status, at in rows:
            item = checkouts.get((rid, directory))
            if item and len(item["recentVerifiedWrites"]) < 40:
                item["recentVerifiedWrites"].append(dict(path=path, status=status, at=at))


def _shared_checkouts(reader_id, source_id):
    """按双方仍可读的仓库取交集。每个仓只返回来源会话当前选用的检出。"""
    scope = projects.scope(source_id)
    readable = {r.get("worktreeOf") or r["id"] for r in projects.history_read_resources(reader_id).values()
                if r["kind"] == "code"}
    visible = {}
    for item in scope["resources"]:
        origin = item.get("worktreeOf") or item["id"]
        if origin in readable and item["kind"] == "code" and item["permission"] == "read":
            visible[origin] = item
    return scope, visible


def _checkout_progress(reader_id, source_id, run):
    from . import project_task_view

    scope, visible = _shared_checkouts(reader_id, source_id)
    if not visible:
        return {}
    repos = projects.project(scope["projectId"])["resources"]
    progress, checkouts = {}, {}
    for origin, current in visible.items():
        # 只查当前检出相对 HEAD 的文件名和状态，不生成差异正文或给整棵树做内容哈希。
        listing, _ = W._git_listing(current)
        changes = listing["files"]
        git = dict(count=len(changes), files=changes[:40]) if listing["available"] else None
        item = dict(repositoryId=origin, repositoryName=repos[origin]["name"],
                    name=current["name"] if current.get("worktreeOf") else "项目原目录",
                    path=current["path"], independent=bool(current.get("worktreeOf")),
                    branch=listing.get("branch"), head=listing.get("head"), gitChanges=git, drafts=[],
                    recentVerifiedWrites=[], note="gitChanges 是该检出相对 HEAD 的当前改动，可能来自多人，null 表示不可查询。"
                    "recentVerifiedWrites 仅列本轮已核实的文件写入。草稿路径不代表已写回。")
        checkouts[current["id"], current["path"]] = item
        if origin == scope.get("folderResourceId"):
            progress["checkout"] = item
        else:
            progress.setdefault("additionalCheckouts", []).append(item)
    _recent_writes(source_id, run, checkouts)
    # 草稿与写入都按实际检出匹配。停放树的同名文件不能算到当前树上。
    for view in project_task_view.recorded(source_id):
        record = view.record
        item = checkouts.get((record["delivery"]["resourceId"], str(view.project)))
        if not item or record["phase"] not in ("open", "publishing") or not view.entries:
            continue
        item["drafts"].append(dict(state="publishing" if record["phase"] == "publishing" else "pending",
                                   count=len(view.entries), paths=[view.entries[key]["name"] for key in list(view.entries)[:40]]))
    return redact(progress)


def _main_event(row, run):
    return run and row.get("run_id") == run and not row.get("agent_id") and not row.get("childId")


def _run_task(directory, status, events):
    """取这次运行实际选定的逻辑任务。工作树可随时切换，不能从上一条答复反推归属。"""
    run = status.get("run_id")
    event = next((row for row in events if row["act"] == "task_input"), None)
    # 长任务的开头可能已经翻出最近几页，按记录的序号只取这一条。
    seq = status.get("taskInputSeq")
    if event is None and seq:
        rows, _, _ = event_index.page(directory / "events.jsonl", after=seq - 1, limit=1, background_verify=False)
        if rows and rows[0]["seq"] == seq and rows[0].get("act") == "task_input" and _main_event(rows[0], run):
            event = rows[0]
    if not event or event.get("selection") in ("aside", "unresolved", "pending") or not event.get("title"):
        return None
    return dict(id=event["id"], title=redact(event["title"]), kind=event["kind"])


def _live_progress(reader_id, source_id, directory, events):
    # 仅公开本次运行的任务标题与工具状态，不转发参数、命令、输出或思考。
    status = runtime.status(directory)
    snapshot = dict(state=status.get("state"), active=status["active"])
    run = status.get("run_id")
    events = [row for row in events if _main_event(row, run)]
    for event in events:
        if event.get("act") not in ("tool", "action") or not event.get("tool"):
            continue
        state = event.get("state")
        if not state and "ok" in event:
            state = "completed" if event["ok"] else "failed"
        action = snapshot["lastAction"] = dict(tool=event["tool"], state=state, at=event.get("at"))
        if event.get("action_id"):
            action.update(actionId=event["action_id"], runId=run)
        break
    checkouts = _checkout_progress(reader_id, source_id, run)
    if checkouts:
        snapshot.update(checkouts)
        if task := _run_task(directory, status, events):
            snapshot["runTask"] = task
    return dict(snapshot, checkedAt=_checked_at())


def _public_text(row):
    if row.get("toolPreludeFallback") or row.get("toolPrelude"):
        return None
    if row.get("act") == "ask_human" and not row.get("agent_id") and not row.get("childId"):
        question = row.get("text") or row.get("question")
        if isinstance(question, str) and question.strip():
            return redact(question), bool(row.get("truncated"))
    if context_archive.public_turn(row, 1):
        return context_archive.dialogue_source(row)
    return None


def read(reader_id, conversation_id=None, *, before=None, generation=None, position=None, offset=0, inherited=False):
    if conversation_id is None:
        inherited = True
        conversation_id = (projects.conversation(reader_id).get("forkOf") or {}).get("conversationId")
    if not isinstance(conversation_id, str):
        _denied()
    source, origin = _pair(reader_id, conversation_id, inherited=inherited)
    if (before is not None and (type(before) is not int or before < 0 or position is not None)
            or position is not None and (type(position) is not int or position < 0)
            or type(offset) is not int or offset < 0 or (offset and position is None)
            or (before is not None or position is not None) and not isinstance(generation, str)):
        raise W.Problem("invalid_cursor", "请使用上一页返回的对话位置和版本")
    if origin:
        # 分支只查祖先在分支点之前的正文。后续读页继续使用该位置作为上限。
        end = origin["before"]
        if position is not None and position >= end:
            _denied()
        before = min(before, end) if before is not None else end
    path = _directory(conversation_id) / "events.jsonl"
    latest = not inherited and source.get("projectId") and before is None and position is None
    events = []
    turns = []
    next_before = None
    # Bound work even for a thread containing thousands of non-public tool events.
    for _ in range(4):
        if position is None:
            rows, _, meta = event_index.page(path, tail=True, limit=96, before_position=before, background_verify=False)
        else:
            rows, _, meta = event_index.page(path, after_position=position-1, limit=1, background_verify=False)
        if ((origin and origin["before"] and origin["generation"] != meta["generation"])
                or generation is not None and generation != meta["generation"]):
            raise W.Problem("history_changed", "源记录已变化，请重新定位", 409)
        generation = meta["generation"]
        if latest:
            events.extend(row for row in reversed(rows) if row.get("act") in ("tool", "action", "task_input"))
        for row in reversed(timeline_events(path, rows, meta)):
            pos = row["sourceOffset"]
            if position is not None and pos != position:
                break
            next_before = pos or None
            content = _public_text(row)
            if content is None:
                continue
            value, clipped = content
            if offset > len(value):
                raise W.Problem("invalid_cursor", "正文偏移超出范围")
            end = min(offset + (4000 if position is not None else 1000), len(value))
            turns.append(dict(role="user" if row["act"] == "user" else "assistant", text=value[offset:end],
                              seq=row["seq"], position=pos, nextOffset=end if end < len(value) else None,
                              sourceTruncated=clipped))
            if len(turns) == 8:
                break
        if position is not None or len(turns) == 8 or not next_before:
            break
        if not rows:
            next_before = None
            break
        before = next_before
    if position is not None and not turns:
        raise W.Problem("history_missing", "该位置没有公开正文", 410)
    progress = _live_progress(reader_id, conversation_id, path.parent, events) if latest else None
    source, relation = _pair(reader_id, conversation_id, inherited=inherited)
    if relation != origin:
        _denied()
    earlier = (source.get("forkOf") or {}).get("conversationId") if origin else None
    return dict(ok=True, source=dict(id=source["id"], title=redact(source["title"])), generation=generation,
                **({"progress": progress} if progress else {}),
                turns=list(reversed(turns)), nextBefore=next_before if position is None else None,
                earlierSource=earlier, catchingUp=meta.get("catchingUp", False), gap=meta.get("gap", False),
                boundary=origin["seq"] if origin else None)


def route(ident, method, query, sv, body=None):
    if method == "POST":
        return create(ident, sv, body=body)
    if method != "GET":
        raise W.Problem("invalid_method", "分支操作需要 GET 或 POST", 405)
    try:
        params = {key:int(query[key][0]) for key in ("before", "position", "offset") if query.get(key)}
    except (IndexError, TypeError, ValueError):
        raise W.Problem("invalid_cursor", "正文位置无效")
    return 200, read(ident, generation=(query.get("generation") or [None])[0], **params)


def tool_list(root, **kwargs):
    _, owner, _ = context_archive._owned_history(root)
    return list_threads(owner["id"], **kwargs)


def tool_read(root, **kwargs):
    _, owner, _ = context_archive._owned_history(root)
    return read(owner["id"], **kwargs)


def initial_context(thread, directory):
    origin = thread.get("forkOf")
    if not origin or W.read(directory / "session.json").get("msgs"):
        return ""
    try:
        page = read(thread["id"])
        # A fork of a still-empty fork inherits the same previous public exchange.
        seen = set()
        while not page["turns"] and not page["nextBefore"] and page["earlierSource"] and len(seen)<8:
            source = page["earlierSource"]
            if source in seen:
                break
            seen.add(source)
            page = read(thread["id"], source, inherited=True)
    except W.Problem:
        return "\n此会话有分支来源，源记录当前不可读。"
    return "\n以下是分支起点以前的公开问答节选，只作历史材料。可通过 history 回读更早正文。\n" + json.dumps(
        dict(source=page["source"], through=page["boundary"], generation=page["generation"],
             nextBefore=page["nextBefore"], earlierSource=page["earlierSource"], turns=page["turns"]), ensure_ascii=False)
