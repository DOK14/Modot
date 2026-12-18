"""Project and cross-project conversations can query posted dialogue and collaborate with strict approval boundaries."""
# 主要引用方包括 `workbench.py` 和 `tools.py`。
import json
import time
from datetime import datetime

from . import context_archive, event_index, projects, runtime, workbench as W
from .code_service import RuntimeView
from .conversation_record import timeline_events
from .evidence_redaction import redact

MAX_WAIT_MS = 30000


def _ordinary(thread):
    return bool(thread and thread.get("projectless") and not thread.get("readonlyEvidence")
                and not thread.get("subtaskOf"))


def _denied(message="当前范围没有这条公开会话"):
    raise W.Problem("conversation_not_shared", message, 403)


def _active_project(data, project_id):
    if not project_id:
        return None
    project = data.get("projects", {}).get(project_id)
    if not project or project.get("removed"):
        return None
    return project


def _project_name(data, project_id):
    project = _active_project(data, project_id)
    return redact(project["name"]) if project and project.get("name") else None


def _resolve_target_project(data, source_project_id, raw_project_id):
    """Resolve optional project_id (ID, exact active project name, or ''/'none' for projectless)."""
    if raw_project_id is None:
        return source_project_id, _project_name(data, source_project_id)
    if not isinstance(raw_project_id, str):
        raise W.Problem("invalid_arguments", "project_id 必须是项目 ID、项目名或空字符串")
    cleaned = raw_project_id.strip()
    if cleaned.lower() in {"", "none", "projectless"}:
        return None, None
    active_projects = [
        p for p in data.get("projects", {}).values()
        if isinstance(p, dict) and p.get("id") and not p.get("removed")
    ]
    for proj in active_projects:
        if proj["id"] == cleaned:
            return proj["id"], redact(proj.get("name") or "") or None
    matches = [proj for proj in active_projects if str(proj.get("name") or "").strip().casefold() == cleaned.casefold()]
    if len(matches) == 1:
        return matches[0]["id"], redact(matches[0].get("name") or "") or None
    if len(matches) > 1:
        raise W.Problem("ambiguous_project", f"存在多个名为「{cleaned}」的活跃项目，请改传具体项目 ID")
    raise W.Problem(
        "project_not_found",
        f"未找到活跃项目「{cleaned}」，可先调用 list_project_conversations(scope=\"all\") 查看可用项目",
        404,
    )


def _reader(data, ident):
    thread = data["threads"].get(ident)
    if not _ordinary(thread):
        _denied()
    project_id = thread.get("projectId")
    if project_id and not _active_project(data, project_id):
        _denied()
    return thread


def _direct_branch(parent, child):
    origin = child.get("forkOf") or {}
    return origin.get("conversationId") == parent["id"] and origin.get("projectId") == parent.get("projectId")


def _direct_handoff(parent, child):
    origin = child.get("handoffFrom") or {}
    return origin.get("conversationId") == parent["id"]


def _relation(reader, source, *, cross_project=False, data=None):
    if not _ordinary(source) or source["id"] == reader["id"]:
        return None
    target_pid = source.get("projectId")
    if target_pid and data is not None and not _active_project(data, target_pid):
        return None
    same_project = target_pid == reader.get("projectId")
    if same_project:
        if _direct_branch(reader, source):
            return "branch"
        if _direct_handoff(reader, source):
            return "handoff"
        if reader.get("projectId"):
            return "source" if (_direct_branch(source, reader) or _direct_handoff(source, reader)) else "peer"
        if _direct_handoff(source, reader):
            return "source"
        return "cross_project" if cross_project else None
    if _direct_handoff(reader, source):
        return "handoff"
    if _direct_handoff(source, reader):
        return "source"
    if cross_project:
        return "cross_project"
    return None


def _pair(reader_id, source_id, *, inherited, cross_project=False):
    if source_id == reader_id:
        # The owner's full history has its own permission-checked read path.
        _denied()
    data = W.registry()
    reader = _reader(data, reader_id)
    project = reader.get("projectId")
    source = data["threads"].get(source_id)
    if not _ordinary(source):
        _denied()
    if source.get("projectId") and not _active_project(data, source.get("projectId")):
        _denied()
    # 显式查询按当前关系读已发布的问答。默认同项目 + 直接分支/交接；跨项目传 cross_project=true 只读开放。
    if not inherited and _relation(reader, source, cross_project=cross_project, data=data):
        return source, None
    if source.get("projectId") == project:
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
    if not inherited and not cross_project and _relation(reader, source, cross_project=True, data=data):
        _denied("当前范围没有这条公开会话；如需跨项目只读查看其他活跃会话，请显式传 cross_project=true")
    _denied()


def _directory(ident):
    directory = RuntimeView()._resolve_sid(ident)
    if directory is None:
        raise W.Problem("history_missing", "原对话记录已不可读", 410)
    return directory


def receipt_source(reader_id, conversation_id):
    """原始动作只在同项目普通会话之间共享，分支/跨项目的公开问答关系本身不授予此能力。"""
    if not isinstance(conversation_id, str):
        _denied()
    source, _ = _pair(reader_id, conversation_id, inherited=False, cross_project=False)
    if not source.get("projectId") or source.get("projectId") != projects.conversation(reader_id).get("projectId"):
        _denied()
    return source


def check_list_receipt(ident, rows, reader_id, *, args=None):
    """已保存的列表保留原顺序与标题，逐条核对今天还能否看见这条会话。"""
    data = W.registry()
    owner = _reader(data, ident)
    viewer = _reader(data, reader_id) if reader_id else owner
    query_args = args if isinstance(args, dict) else {}
    cross = query_args.get("scope") == "all" or query_args.get("project_id") is not None
    for row in rows:
        target = data["threads"].get(row["id"])
        if (not _relation(owner, target, cross_project=cross, data=data)
                or (row["id"] != viewer["id"] and not _relation(viewer, target, cross_project=cross, data=data))):
            _denied()


def check_query_receipt(ident, args, reader_id, *, progress):
    """公开问答只看会话关系。含检出路径的快照沿用实时进度的目录范围。"""
    source_id = args.get("conversation_id")
    inherited = source_id is None
    cross_project = bool(args.get("cross_project")) and not inherited
    if inherited:
        source_id = (projects.conversation(ident).get("forkOf") or {}).get("conversationId")
    _pair(ident, source_id, inherited=inherited, cross_project=cross_project)
    if reader_id and reader_id != source_id:
        if cross_project:
            _pair(reader_id, source_id, inherited=False, cross_project=True)
        else:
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


def _conversation_card(*, kind, conversation_id, title, project_id, project_name, mode, cross_project,
                       started, queued=False, run_id=None, preview=""):
    return dict(
        kind=kind,
        conversationId=conversation_id,
        title=redact(title),
        projectId=project_id,
        projectName=redact(project_name) if project_name else None,
        mode=mode,
        crossProject=bool(cross_project),
        started=bool(started),
        queued=bool(queued),
        runId=run_id,
        preview=redact(str(preview or "").strip()[:160]),
    )


def assign(source_id, args, sv, validate_live):
    """Create a fresh handoff conversation (default) or same-project frozen branch and optionally launch its task."""
    from . import permissions, project_download

    allowed = {"title", "task", "mode", "project_id", "start"}
    if not isinstance(args, dict) or not {"title", "task"} <= args.keys() or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "请提供新会话标题（title）与任务说明（task），可选 mode / project_id / start")
    raw_title = args.get("title")
    raw_task = args.get("task")
    if not isinstance(raw_title, str) or not raw_title.strip() or not isinstance(raw_task, str) or not raw_task.strip():
        raise W.Problem("invalid_arguments", "title 与 task 必须是非空字符串")
    title = raw_title.strip()
    task = raw_task.strip()
    if len(title) > 100:
        raise W.Problem("invalid_arguments", "新会话标题请控制在 100 字以内")
    mode = args.get("mode", "handoff")
    if mode not in {"handoff", "fork"}:
        raise W.Problem("invalid_arguments", "mode 仅支持 handoff（轻量干净交接）或 fork（同项目冻结分支）")
    start = args.get("start", True)
    if type(start) is not bool:
        raise W.Problem("invalid_arguments", "start 必须是布尔值")
    raw_project_id = args.get("project_id")

    # 1. 在 W._lock 外读取快照并核验参数与目标项目，避免审批等待期间死锁宿主锁。
    validate_live()
    data = W.registry()
    source_thread = _reader(data, source_id)
    if source_thread.get("archived"):
        _denied("已归档会话不能发起新的协同会话")
    if not project_download.accepts_thread(source_thread):
        raise W.Problem("branch_assignment", "请从普通会话创建协同或分支会话", 403)
    source_project_id = source_thread.get("projectId") or None
    source_project_name = _project_name(data, source_project_id)
    target_project_id, target_project_name = _resolve_target_project(data, source_project_id, raw_project_id)
    cross_project = target_project_id != source_project_id
    if mode == "fork" and cross_project:
        raise W.Problem("invalid_arguments", "跨项目请使用 mode=\"handoff\"（轻量交接），不支持跨项目冻结分叉")

    # 2. 按权限边界授权：同项目遵循当前档位（ask 弹窗 / auto 与 full 放行）；跨项目一律 human_only=True 强制人工批准！
    action_payload = dict(
        kind="conversation-create",
        tool="fork_conversation",
        handoffMode=mode,
        crossProject=cross_project,
        sourceConversationId=source_id,
        sourceTitle=redact(source_thread["title"]),
        sourceProjectId=source_project_id,
        sourceProjectName=source_project_name,
        targetProjectId=target_project_id,
        targetProjectName=target_project_name,
        targetTitle=redact(title),
        taskPreview=redact(task[:400]),
        start=start,
    )
    session_scope = None if cross_project else dict(
        kind="conversation-collab",
        target=source_project_id or "__projectless__",
        label="允许本会话在当前项目内新建或转发协同会话",
    )
    grant_id = permissions.authorize(
        action_payload,
        human_only=cross_project,
        validate_live=validate_live,
        session_scope=session_scope,
    )

    # 3. 拿到授权后在 W._lock 内二次校验防 TOCTOU，创建会话并按需派发任务。
    with W._lock:
        validate_live()
        latest = W.registry()
        thread = _reader(latest, source_id)
        if thread.get("archived") or not project_download.accepts_thread(thread):
            raise W.Problem("branch_assignment", "源会话状态已变化，无法创建协同会话", 403)
        if (thread.get("projectId") or None) != source_project_id:
            raise W.Problem("scope_changed", "源会话所属项目在审批期间发生变化，请重试", 409)
        if target_project_id and not _active_project(latest, target_project_id):
            raise W.Problem("project_not_found", "目标项目已不可用，未创建新会话", 409)
        target_project_name = _project_name(latest, target_project_id)
        source_project_name = _project_name(latest, source_project_id)
        now = time.time()
        relayed_from = dict(
            conversationId=source_id,
            title=redact(thread["title"]),
            projectId=source_project_id,
            projectName=source_project_name,
            mode=mode,
            at=now,
        )
        if mode == "fork":
            code, child = create(source_id, sv, title=title)
        else:
            handoff_origin = dict(relayed_from)
            code, child = W.conversation_route(
                "POST",
                ["conversations", "threads"],
                {},
                dict(title=title, projectId=target_project_id, workFolder=not target_project_id),
                sv,
                handoff_origin=handoff_origin,
            )
        if code != 200:
            return dict(child, ok=False, **({"approvalRefs": [grant_id]} if grant_id else {}))
        ident = child["id"]
        if not start:
            card = _conversation_card(
                kind="create",
                conversation_id=ident,
                title=title,
                project_id=target_project_id,
                project_name=target_project_name,
                mode=mode,
                cross_project=cross_project,
                started=False,
                preview=task,
            )
            return dict(
                ok=True,
                started=False,
                conversationId=ident,
                title=title,
                mode=mode,
                projectId=target_project_id,
                projectName=target_project_name,
                crossProject=cross_project,
                conversationCard=card,
                **({"approvalRefs": [grant_id]} if grant_id else {}),
            )
        # 若首问启动失败，仍交回已建好的会话，避免把“建好了”误报成“在运行”。
        try:
            validate_live()
            code, launch = W.conversation_route(
                "POST",
                ["conversations", "threads", ident, "send"],
                {},
                {"text": task},
                sv,
                relayed_from=relayed_from,
            )
        except W.Problem as exc:
            code, launch = exc.status, dict(code=exc.code, error=exc.message)
        if code != 200:
            card = _conversation_card(
                kind="create",
                conversation_id=ident,
                title=title,
                project_id=target_project_id,
                project_name=target_project_name,
                mode=mode,
                cross_project=cross_project,
                started=False,
                preview=task,
            )
            return dict(
                launch,
                ok=False,
                conversationId=ident,
                title=title,
                mode=mode,
                projectId=target_project_id,
                projectName=target_project_name,
                crossProject=cross_project,
                started=False,
                conversationCard=card,
                **({"approvalRefs": [grant_id]} if grant_id else {}),
            )
        card = _conversation_card(
            kind="create",
            conversation_id=ident,
            title=title,
            project_id=target_project_id,
            project_name=target_project_name,
            mode=mode,
            cross_project=cross_project,
            started=not bool(launch.get("queued")),
            queued=bool(launch.get("queued")),
            run_id=launch.get("runId"),
            preview=task,
        )
        return dict(
            ok=True,
            started=not bool(launch.get("queued")),
            queued=bool(launch.get("queued")),
            conversationId=ident,
            title=title,
            mode=mode,
            projectId=target_project_id,
            projectName=target_project_name,
            crossProject=cross_project,
            runId=launch.get("runId"),
            conversationCard=card,
            **({"approvalRefs": [grant_id]} if grant_id else {}),
        )


def relay(source_id, args, sv, validate_live):
    """Send a collaborative follow-up message to another ordinary conversation with strict cross-project approval."""
    from . import permissions, project_download

    allowed = {"conversation_id", "message", "cross_project", "mode"}
    if not isinstance(args, dict) or not {"conversation_id", "message"} <= args.keys() or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "请提供目标会话 conversation_id 与消息内容 message")
    target_id = args.get("conversation_id")
    raw_message = args.get("message")
    if not isinstance(target_id, str) or not target_id.strip() or not isinstance(raw_message, str) or not raw_message.strip():
        raise W.Problem("invalid_arguments", "conversation_id 与 message 必须是非空字符串")
    target_id = target_id.strip()
    message = raw_message.strip()
    cross_flag = args.get("cross_project", False)
    if type(cross_flag) is not bool:
        raise W.Problem("invalid_arguments", "cross_project 必须是布尔值")
    delivery_mode = args.get("mode", "queued")
    if delivery_mode not in {"queued", "steer"}:
        raise W.Problem("invalid_arguments", "mode 仅支持 queued（排队）或 steer（步边界调整）")
    if target_id == source_id:
        raise W.Problem("invalid_arguments", "不能向当前会话自身发送跨会话消息")

    # 1. 在 W._lock 外校验源/目标会话与跨项目边界。
    validate_live()
    data = W.registry()
    source_thread = _reader(data, source_id)
    if source_thread.get("archived") or not project_download.accepts_thread(source_thread):
        raise W.Problem("conversation_relay_denied", "当前会话不能发起跨会话发送", 403)
    target_thread = data["threads"].get(target_id)
    if not _ordinary(target_thread):
        _denied("目标会话不存在或不是普通可对话会话")
    if target_thread.get("archived"):
        raise W.Problem("archived_conversation", "目标会话已归档，无法发送协同消息", 409)
    source_pid = source_thread.get("projectId") or None
    target_pid = target_thread.get("projectId") or None
    if target_pid and not _active_project(data, target_pid):
        _denied("目标会话所属项目已不可用")
    actual_cross = target_pid != source_pid
    if actual_cross and not cross_flag:
        raise W.Problem(
            "cross_project_required",
            "目标会话属于不同项目（或普通无项目会话），跨项目发送必须显式传 cross_project=true 且经用户亲自批准",
            403,
        )
    source_project_name = _project_name(data, source_pid)
    target_project_name = _project_name(data, target_pid)

    # 2. 按权限边界授权：同项目遵循当前档位；跨项目一律 human_only=True 强制人工批准！
    action_payload = dict(
        kind="conversation-relay",
        tool="send_to_conversation",
        crossProject=actual_cross,
        sourceConversationId=source_id,
        sourceTitle=redact(source_thread["title"]),
        sourceProjectId=source_pid,
        sourceProjectName=source_project_name,
        targetConversationId=target_id,
        targetTitle=redact(target_thread["title"]),
        targetProjectId=target_pid,
        targetProjectName=target_project_name,
        deliveryMode=delivery_mode,
        messagePreview=redact(message[:400]),
    )
    session_scope = None if actual_cross else dict(
        kind="conversation-collab",
        target=source_pid or "__projectless__",
        label="允许本会话在当前项目内新建或转发协同会话",
    )
    grant_id = permissions.authorize(
        action_payload,
        human_only=actual_cross,
        validate_live=validate_live,
        session_scope=session_scope,
    )

    # 3. 拿到授权后在 W._lock 内二次校验并投递消息。
    with W._lock:
        validate_live()
        latest = W.registry()
        source_now = _reader(latest, source_id)
        target_now = latest["threads"].get(target_id)
        if not _ordinary(target_now) or target_now.get("archived"):
            raise W.Problem("archived_conversation", "目标会话状态已变化或已归档，未发送消息", 409)
        if (source_now.get("projectId") or None) != source_pid or (target_now.get("projectId") or None) != target_pid:
            raise W.Problem("scope_changed", "源或目标会话所属项目在审批期间发生变化，请重试", 409)
        if target_pid and not _active_project(latest, target_pid):
            _denied("目标会话所属项目已不可用")
        source_project_name = _project_name(latest, source_pid)
        target_project_name = _project_name(latest, target_pid)
        relayed_from = dict(
            conversationId=source_id,
            title=redact(source_now["title"]),
            projectId=source_pid,
            projectName=source_project_name,
            mode="relay",
            at=time.time(),
        )
        try:
            code, launch = W.conversation_route(
                "POST",
                ["conversations", "threads", target_id, "send"],
                {},
                {"text": message, "mode": delivery_mode},
                sv,
                relayed_from=relayed_from,
            )
        except W.Problem as exc:
            code, launch = exc.status, dict(code=exc.code, error=exc.message)
        if code != 200:
            return dict(
                launch,
                ok=False,
                conversationId=target_id,
                title=redact(target_now["title"]),
                projectId=target_pid,
                projectName=target_project_name,
                crossProject=actual_cross,
                started=False,
                queued=False,
                **({"approvalRefs": [grant_id]} if grant_id else {}),
            )
        queued = bool(launch.get("queued"))
        card = _conversation_card(
            kind="relay",
            conversation_id=target_id,
            title=redact(target_now["title"]),
            project_id=target_pid,
            project_name=target_project_name,
            mode="relay",
            cross_project=actual_cross,
            started=not queued,
            queued=queued,
            run_id=launch.get("runId"),
            preview=message,
        )
        return dict(
            ok=True,
            conversationId=target_id,
            title=redact(target_now["title"]),
            projectId=target_pid,
            projectName=target_project_name,
            crossProject=actual_cross,
            started=not queued,
            queued=queued,
            runId=launch.get("runId"),
            note=launch.get("note"),
            conversationCard=card,
            **({"approvalRefs": [grant_id]} if grant_id else {}),
        )


def _latest_public_preview(directory):
    if not directory:
        return None
    path = directory / "events.jsonl"
    if not path.exists():
        return None
    try:
        rows, _, meta = event_index.page(path, tail=True, limit=18, background_verify=False)
        for row in reversed(timeline_events(path, rows, meta)):
            content = _public_text(row)
            if content is None:
                continue
            value, _ = content
            line = " ".join(str(value or "").split())
            if line:
                return redact(line[:120] + ("…" if len(line) > 120 else ""))
    except Exception:
        return None
    return None


def _safe_live_phase(status, awaiting_approval):
    state = str(status.get("state") or "unknown")
    if awaiting_approval or state == "waiting_approval":
        return "waiting_approval"
    if state == "needs_human":
        return "needs_human"
    if status.get("active"):
        return "running"
    return state


def list_threads(reader_id, query="", after="", *, scope="project", project_id=None):
    from . import permissions

    if (not isinstance(query, str) or len(query) > 140
            or not isinstance(after, str) or len(after) > 100
            or scope not in {"project", "all"}
            or (project_id is not None and (not isinstance(project_id, str) or len(project_id) > 140))):
        raise W.Problem("invalid_cursor", "会话查找条件无效")
    data = W.registry()
    reader = _reader(data, reader_id)
    cross = scope == "all" or project_id is not None
    filter_pid = None
    has_project_filter = project_id is not None
    if has_project_filter:
        filter_pid, _ = _resolve_target_project(data, reader.get("projectId"), project_id)
    found = sorted(
        (
            t for t in data["threads"].values()
            if _relation(reader, t, cross_project=cross, data=data)
            and (not has_project_filter or (t.get("projectId") or None) == filter_pid)
            and t["id"] > after
            and query.casefold() in t["title"].casefold()
        ),
        key=lambda t: t["id"],
    )
    result = []
    for thread in found[:12]:
        directory = RuntimeView()._resolve_sid(thread["id"])
        status = runtime.status(directory) if directory else {}
        run = status.get("run_id")
        awaiting = bool(run and status.get("active") and permissions.waiting_for_run(run))
        pid = thread.get("projectId") or None
        row = dict(
            id=thread["id"],
            title=redact(thread["title"]),
            projectId=pid,
            projectName=_project_name(data, pid),
            state=status.get("state", "unknown"),
            livePhase=_safe_live_phase(status, awaiting),
            relation=_relation(reader, thread, cross_project=cross, data=data),
            active=bool(status.get("active")),
            archived=bool(thread.get("archived")),
            lastActivityAt=status.get("updated") or thread.get("created"),
        )
        if cross:
            preview = _latest_public_preview(directory)
            if preview:
                row["latestReplyPreview"] = preview
        result.append(row)
    latest = W.registry()
    current_reader = _reader(latest, reader_id)
    if current_reader.get("projectId") != reader.get("projectId"):
        _denied()
    visible = [
        row for row in result
        if _relation(current_reader, latest["threads"].get(row["id"]), cross_project=cross, data=latest) == row["relation"]
    ]
    out = dict(
        ok=True,
        scope="all" if cross else "project",
        conversations=visible,
        checkedAt=_checked_at(),
        nextAfter=result[-1]["id"] if len(found) > 12 else None,
    )
    if cross:
        active_projects = sorted(
            (
                dict(id=p["id"], name=redact(p.get("name") or ""))
                for p in latest.get("projects", {}).values()
                if isinstance(p, dict) and p.get("id") and not p.get("removed")
            ),
            key=lambda p: (p["name"].casefold(), p["id"]),
        )
        out["projects"] = active_projects
    return out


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
    if not visible or not scope.get("projectId"):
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
    from . import permissions

    # 仅公开本次运行的任务标题与脱敏工具状态，绝不转发参数、命令、输出或思考正文。
    status = runtime.status(directory)
    run = status.get("run_id")
    awaiting = bool(run and status.get("active") and permissions.waiting_for_run(run))
    snapshot = dict(
        state=status.get("state"),
        active=status["active"],
        phase=_safe_live_phase(status, awaiting),
        awaitingApproval=awaiting,
    )
    if run:
        snapshot["runId"] = run
    started = status.get("started")
    if status.get("active") and isinstance(started, (int, float)) and started > 0:
        snapshot["elapsedSec"] = round(max(0.0, time.time() - float(started)), 1)
    events = [row for row in events if _main_event(row, run)]
    recent_actions = []
    seen_action_keys = set()
    for event in events:
        if event.get("act") not in ("tool", "action") or not event.get("tool"):
            continue
        state = event.get("state")
        if not state and "ok" in event:
            state = "completed" if event["ok"] else "failed"
        action = dict(tool=event["tool"], state=state, at=event.get("at"))
        if event.get("action_id"):
            action.update(actionId=event["action_id"], runId=run)
        if "lastAction" not in snapshot:
            snapshot["lastAction"] = dict(action)
        dedupe_key = event.get("action_id") or (event["tool"], event.get("at"), state)
        if dedupe_key not in seen_action_keys and len(recent_actions) < 6:
            seen_action_keys.add(dedupe_key)
            recent_actions.append(dict(
                tool=event["tool"],
                state=state,
                at=event.get("at"),
                **({"actionId": event["action_id"]} if event.get("action_id") else {}),
            ))
    if recent_actions:
        snapshot["recentActions"] = list(reversed(recent_actions))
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


def _latest_reply_offset(path):
    try:
        rows, _, meta = event_index.page(path, tail=True, limit=24, background_verify=False)
        for row in reversed(timeline_events(path, rows, meta)):
            if row.get("act") in {"say", "ask_human"} and _public_text(row) is not None:
                return row.get("sourceOffset", -1)
    except Exception:
        pass
    return -1


def _wait_for_progress(path, wait_ms):
    """原生宿主等待：等待目标会话完成当前轮、需要人工介入或产出新公开答复，避免模型用 shell sleep 轮询。"""
    from . import permissions
    from .tools import current_stop

    started = time.monotonic()
    directory = path.parent
    status = runtime.status(directory)
    run = status.get("run_id")
    awaiting = bool(run and status.get("active") and permissions.waiting_for_run(run))
    if not status.get("active") or awaiting or status.get("state") in {"needs_human", "waiting_approval"}:
        return dict(waitedMs=0, reason="settled", stillActive=bool(status.get("active")))
    initial_reply_offset = _latest_reply_offset(path)
    deadline = started + (wait_ms / 1000.0)
    reason = "timeout"
    while True:
        stop = current_stop()
        if stop and stop():
            reason = "stopped"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = "timeout"
            break
        time.sleep(min(0.25, remaining))
        status = runtime.status(directory)
        run = status.get("run_id")
        if not status.get("active"):
            reason = "completed"
            break
        awaiting = bool(run and permissions.waiting_for_run(run))
        if awaiting or status.get("state") in {"needs_human", "waiting_approval"}:
            reason = "waiting_human"
            break
        if _latest_reply_offset(path) > initial_reply_offset:
            reason = "new_reply"
            break
    status = runtime.status(directory)
    return dict(
        waitedMs=int(round((time.monotonic() - started) * 1000)),
        reason=reason,
        stillActive=bool(status.get("active")),
    )


def read(reader_id, conversation_id=None, *, before=None, generation=None, position=None, offset=0,
         inherited=False, cross_project=False, wait_ms=0):
    if type(cross_project) is not bool:
        raise W.Problem("invalid_arguments", "cross_project 必须是布尔值")
    if type(wait_ms) is not int or wait_ms < 0 or wait_ms > MAX_WAIT_MS:
        raise W.Problem("invalid_arguments", f"wait_ms 必须是 0 到 {MAX_WAIT_MS} 之间的整数")
    if conversation_id is None:
        inherited = True
        cross_project = False
        conversation_id = (projects.conversation(reader_id).get("forkOf") or {}).get("conversationId")
    if not isinstance(conversation_id, str):
        _denied()
    source, origin = _pair(reader_id, conversation_id, inherited=inherited, cross_project=cross_project)
    if (before is not None and (type(before) is not int or before < 0 or position is not None)
            or position is not None and (type(position) is not int or position < 0)
            or type(offset) is not int or offset < 0 or (offset and position is None)
            or (before is not None or position is not None) and not isinstance(generation, str)):
        raise W.Problem("invalid_cursor", "请使用上一页返回的对话位置和版本")
    if origin:
        end = origin["before"]
        if position is not None and position >= end:
            _denied()
        before = min(before, end) if before is not None else end
    path = _directory(conversation_id) / "events.jsonl"
    wait_info = None
    if wait_ms > 0 and not inherited and before is None and position is None:
        wait_info = _wait_for_progress(path, wait_ms)
    latest = (
        not inherited
        and before is None
        and position is None
        and (bool(source.get("projectId")) or cross_project or wait_ms > 0 or bool(source.get("handoffFrom")))
    )
    events = []
    turns = []
    next_before = None
    # Bound work even for a thread containing thousands of non-public tool events.
    for _ in range(4):
        if position is None:
            rows, _, meta = event_index.page(path, tail=True, limit=96, before_position=before, background_verify=False)
        else:
            rows, _, meta = event_index.page(path, after_position=position - 1, limit=1, background_verify=False)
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
    source, relation = _pair(reader_id, conversation_id, inherited=inherited, cross_project=cross_project)
    if relation != origin:
        _denied()
    earlier = (source.get("forkOf") or {}).get("conversationId") if origin else None
    data = W.registry()
    pid = source.get("projectId") or None
    return dict(
        ok=True,
        source=dict(id=source["id"], title=redact(source["title"]), projectId=pid, projectName=_project_name(data, pid)),
        generation=generation,
        **({"progress": progress} if progress else {}),
        **({"wait": wait_info} if wait_info else {}),
        turns=list(reversed(turns)),
        nextBefore=next_before if position is None else None,
        earlierSource=earlier,
        catchingUp=meta.get("catchingUp", False),
        gap=meta.get("gap", False),
        boundary=origin["seq"] if origin else None,
    )


def route(ident, method, query, sv, body=None):
    if method == "POST":
        return create(ident, sv, body=body)
    if method != "GET":
        raise W.Problem("invalid_method", "分支操作需要 GET 或 POST", 405)
    try:
        params = {key: int(query[key][0]) for key in ("before", "position", "offset") if query.get(key)}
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
        while not page["turns"] and not page["nextBefore"] and page["earlierSource"] and len(seen) < 8:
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
