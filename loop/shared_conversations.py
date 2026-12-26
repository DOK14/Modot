"""Project and cross-project conversations can query posted dialogue and collaborate with strict approval boundaries."""
import json
import time
from datetime import datetime
from pathlib import Path

from . import context_archive, event_index, projects, runtime, workbench as W
from .code_service import RuntimeView
from .conversation_record import timeline_events
from .evidence_redaction import redact

MAX_WAIT_MS = 30000
WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS = 120000
WAIT_CONVERSATIONS_MAX_TIMEOUT_MS = 150000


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


def _project_has_git(data, project_id) -> bool:
    """检查目标活跃项目的主代码目录是否为真实 Git 仓库，用于非 Git 项目静默跳过 Worktree。"""
    project = _active_project(data, project_id)
    if not project:
        return False
    for res in (project.get("resources") or {}).values():
        if not isinstance(res, dict):
            continue
        if res.get("kind") == "code" and res.get("path") and not res.get("worktreeOf"):
            try:
                if (Path(res["path"]) / ".git").exists():
                    return True
            except OSError:
                continue
    return False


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
    if (
        isinstance(source, dict)
        and isinstance(source.get("subtaskOf"), dict)
        and source["subtaskOf"].get("parentId") == reader_id
        and not source.get("readonlyEvidence")
    ):
        return source, None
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


def _perm_rank(mode: str) -> int:
    return {"ask": 0, "auto": 1, "full": 2}.get(str(mode or "ask").lower(), 0)


def _active_supervised_children(data, parent_id: str) -> list[dict]:
    out = []
    for t in (data.get("threads") or {}).values():
        if not isinstance(t, dict) or t.get("archived"):
            continue
        hf = t.get("handoffFrom") or {}
        fk = t.get("forkOf") or {}
        if hf.get("conversationId") == parent_id or fk.get("conversationId") == parent_id:
            d = RuntimeView()._resolve_sid(t["id"])
            st = runtime.status(d) if d else {}
            if st.get("active"):
                out.append(t)
    return out


def assign(source_id, args, sv, validate_live):
    """Create a fresh handoff conversation (default) or same-project frozen branch and optionally launch its task."""
    from . import cli_engines, permissions, project_download

    allowed = {"title", "task", "mode", "project_id", "start", "engine", "model", "effort", "worktree"}
    if not isinstance(args, dict) or "title" not in args or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "请提供新会话标题（title），start=true 时须提供任务说明（task），可选 mode / project_id / start / engine / model / effort / worktree")
    raw_title = args.get("title")
    start = args.get("start", True)
    if type(start) is not bool:
        raise W.Problem("invalid_arguments", "start 必须是布尔值")
    raw_task = args.get("task")
    if not isinstance(raw_title, str) or not raw_title.strip():
        raise W.Problem("invalid_arguments", "title 必须是非空字符串")
    if start:
        if not isinstance(raw_task, str) or not raw_task.strip():
            raise W.Problem("invalid_arguments", "start=true 时 task 必须是非空字符串")
        task = raw_task.strip()
    else:
        if raw_task is not None and not isinstance(raw_task, str):
            raise W.Problem("invalid_arguments", "task 必须是字符串")
        task = (raw_task or "").strip()
    title = raw_title.strip()
    if len(title) > 100:
        raise W.Problem("invalid_arguments", "新会话标题请控制在 100 字以内")
    mode = args.get("mode", "handoff")
    if mode not in {"handoff", "fork"}:
        raise W.Problem("invalid_arguments", "mode 仅支持 handoff（轻量干净交接）或 fork（同项目冻结分支）")
    raw_project_id = args.get("project_id")
    raw_engine = str(args.get("engine") or "").strip()
    raw_model = str(args.get("model") or "").strip()
    raw_effort = str(args.get("effort") or "").strip()
    want_worktree = args.get("worktree", None)
    if want_worktree is not None and type(want_worktree) is not bool:
        raise W.Problem("invalid_arguments", "worktree 必须是布尔值")
    engine_binding = None
    if raw_engine or raw_model or raw_effort:
        engine_binding = cli_engines.resolve_engine_choice(raw_engine, raw_model, raw_effort)
        if engine_binding is None:
            raise W.Problem(
                "invalid_engine",
                f"未找到可用引擎或模型档案（engine={raw_engine!r}, model={raw_model!r}），请先调 modot_list_engines 核对",
            )

    # 1. 在 W._lock 外读取快照并核验参数与目标项目，避免审批等待期间死锁宿主锁。
    validate_live()
    data = W.registry()
    source_thread = _reader(data, source_id)
    if source_thread.get("archived"):
        _denied("已归档会话不能发起新的协同会话")
    if not project_download.accepts_thread(source_thread):
        raise W.Problem("branch_assignment", "请从普通会话创建协同或分支会话", 403)
    # 防套娃硬护栏（max_depth = 1）：已经是由父会话派生的协同/监督子会话，禁止再派生孙会话
    if source_thread.get("handoffFrom") or source_thread.get("subtaskOf"):
        raise W.Problem(
            "recursion_blocked",
            "防递归护栏生效（max_depth=1）：当前会话本身是父会话派生的子会话，不能继续派生新的监督子会话",
            403,
        )
    if len(_active_supervised_children(data, source_id)) >= 8:
        raise W.Problem(
            "too_many_children",
            "单个父会话最多同时监督 8 个运行中的子会话，请先等待或收尾已有子会话",
            409,
        )
    source_project_id = source_thread.get("projectId") or None
    source_project_name = _project_name(data, source_project_id)
    target_project_id, target_project_name = _resolve_target_project(data, source_project_id, raw_project_id)
    cross_project = target_project_id != source_project_id
    if mode == "fork" and cross_project:
        raise W.Problem("invalid_arguments", "跨项目请使用 mode=\"handoff\"（轻量交接），不支持跨项目冻结分叉")

    # 2. 按权限边界授权：同项目遵循当前档位；跨项目默认 human_only=True，若用户在设置开启「自主跨项目派单」则按当前档位自动放行。
    autonomous_cross = permissions.allow_autonomous_cross_project()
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
        **({"engineBinding": engine_binding} if engine_binding else {}),
    )
    session_scope = None if (cross_project and not autonomous_cross) else dict(
        kind="conversation-collab",
        target="__cross_project__" if cross_project else (source_project_id or "__projectless__"),
        label="允许本会话自主跨项目新建或驱动协同会话" if cross_project else "允许本会话在当前项目内新建或转发协同会话",
    )
    grant_id = permissions.authorize(
        action_payload,
        human_only=(cross_project and not autonomous_cross),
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
        has_git = _project_has_git(latest, target_project_id) if target_project_id else False
        should_create_worktree = bool(
            mode != "fork"
            and target_project_id
            and has_git
            and (want_worktree is True or (want_worktree is None and engine_binding is not None))
        )
        if mode == "fork":
            code, child = create(source_id, sv, title=title)
            if code == 200 and engine_binding:
                W.change_registry(lambda reg: reg["threads"][child["id"]].__setitem__("engineBinding", engine_binding))
                child = dict(child, engineBinding=engine_binding)
        else:
            handoff_origin = dict(relayed_from)
            create_body = dict(
                title=title,
                projectId=target_project_id,
                workFolder=not target_project_id,
                **({"engineBinding": engine_binding} if engine_binding else {}),
            )
            if target_project_id:
                if want_worktree is False or not has_git:
                    create_body["worktreeMode"] = "local"
                elif should_create_worktree:
                    create_body["worktreeMode"] = "auto"
            code, child = W.conversation_route(
                "POST",
                ["conversations", "threads"],
                {},
                create_body,
                sv,
                handoff_origin=handoff_origin,
            )
        if code != 200:
            return dict(child, ok=False, **({"approvalRefs": [grant_id]} if grant_id else {}))
        ident = child["id"]
        # 权限策略：
        # - 若用户在设置中显式开启了「派生子会话继承父会话权限」，则子会话（含同项目与跨项目）直接继承父会话当前的权限档位与沙箱草稿开关；
        # - 默认关闭时沿用保守的「只降不升」护栏：若子会话默认权限高于父会话则向下压平。
        inherited_permission = False
        try:
            parent_prof = permissions.profile(source_id)
            child_prof = permissions.profile(ident)
            if permissions.inherit_parent_permission():
                inherited = dict(
                    mode=parent_prof["mode"],
                    sandboxMode=parent_prof.get("sandboxMode", child_prof.get("sandboxMode")),
                    sandboxDraft=parent_prof.get("sandboxDraft", False),
                    revision=1,
                )
                permissions.save_new_chat_profile(ident, inherited)
                inherited_permission = True
            elif _perm_rank(child_prof.get("mode")) > _perm_rank(parent_prof.get("mode")):
                clamped = dict(
                    mode=parent_prof["mode"],
                    sandboxMode=parent_prof.get("sandboxMode", child_prof.get("sandboxMode")),
                    sandboxDraft=parent_prof.get("sandboxDraft", False),
                    revision=1,
                )
                permissions.save_new_chat_profile(ident, clamped)
        except Exception:
            pass

        # 若目标项目为 Git 仓库且请求了独立工作树（或外部 CLI 派单未显式关掉 worktree），
        # 在首轮发消息前立即预建并绑定独立 Git Worktree 分支，避免外部 CLI/原生 API 落回 main 主分支；
        # 非 Git 项目或显式 worktree=False 时静默跳过，不产生告警或错误。
        worktree_info = None
        worktree_notice = None
        if should_create_worktree:
            try:
                from . import managed_checkouts
                child_scope = projects.scope(ident)
                primary_code = next(
                    (
                        r for r in (child_scope.get("resources") or [])
                        if r.get("kind") == "code" and r.get("path") and not r.get("worktreeOf")
                    ),
                    None,
                )
                if primary_code and (Path(primary_code["path"]) / ".git").exists():
                    wt_label = f"{(title or '子会话')[:24]} · 工作树"
                    wt_choices = managed_checkouts.switch(
                        W.registry()["threads"][ident],
                        primary_code,
                        {"operation": "create", "name": wt_label, "source": "committed"},
                        sv,
                    )
                    cur_id = wt_choices.get("current")
                    cur_item = next(
                        (it for it in (wt_choices.get("items") or []) if it.get("id") == cur_id),
                        None,
                    )
                    if cur_item and cur_id != primary_code["id"]:
                        worktree_info = {
                            "id": cur_item["id"],
                            "name": cur_item.get("name") or wt_label,
                            "branch": cur_item.get("branch") or "",
                            "path": cur_item.get("path") or "",
                        }
            except W.Problem as wt_exc:
                worktree_notice = f"未能自动创建独立 Git 工作树（已回退项目目录）：{wt_exc.message}"
            except Exception as wt_exc:
                worktree_notice = f"未能自动创建独立 Git 工作树（已回退项目目录）：{wt_exc}"

        if not start:
            if task:
                # 持久化草稿任务，待后续 modot_send_to_conversation 唤醒时自动并入首轮上下文，避免草稿 task 静默丢失
                W.change_registry(
                    lambda reg: reg["threads"][ident].__setitem__("pendingDraftTask", task)
                    if ident in reg.get("threads", {}) else None
                )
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
                **({"inheritedPermission": True} if inherited_permission else {}),
                **({"worktree": worktree_info} if worktree_info else {}),
                **({"worktreeNotice": worktree_notice} if worktree_notice else {}),
                **({"pendingDraftTaskSaved": True} if task else {}),
                **({"engineBinding": engine_binding} if engine_binding else {}),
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
            **({"inheritedPermission": True} if inherited_permission else {}),
            **({"worktree": worktree_info} if worktree_info else {}),
            **({"worktreeNotice": worktree_notice} if worktree_notice else {}),
            **({"engineBinding": engine_binding} if engine_binding else {}),
            conversationCard=card,
            **({"approvalRefs": [grant_id]} if grant_id else {}),
        )


def create_project(source_id, args, sv, validate_live):
    """允许总控父会话在 Modot 工作总目录新建项目文件夹（可选初始化 Git），随后可向该项目派发多引擎子会话。"""
    import os
    import shutil
    import subprocess
    from . import permissions, project_download, work_folders

    if not isinstance(args, dict):
        raise W.Problem("invalid_arguments", "请提供新项目名称")
    name = str(args.get("name") or "").strip()[:80]
    if not name:
        raise W.Problem("invalid_arguments", "请提供非空项目名称（name）")
    init_git = bool(args.get("init_git", True))
    description = str(args.get("description") or "").strip()[:400]

    data = W.registry()
    source_thread = _reader(data, source_id)
    if source_thread.get("archived") or not project_download.accepts_thread(source_thread):
        raise W.Problem("branch_assignment", "当前会话状态不支持新建项目", 403)
    if source_thread.get("handoffFrom") or source_thread.get("subtaskOf"):
        raise W.Problem(
            "recursion_blocked",
            "防递归护栏生效（max_depth=1）：受监督子会话不能自主创建新项目，请由总控父会话创建",
            403,
        )

    autonomous = permissions.allow_agent_create_project()
    action_payload = dict(
        kind="project-create",
        tool="create_project",
        name=redact(name),
        initGit=init_git,
        description=redact(description),
        sourceConversationId=source_id,
        sourceTitle=redact(source_thread["title"]),
    )
    session_scope = dict(
        kind="project-create",
        target="__work_folders__",
        label="允许本会话在 Modot 工作总目录新建项目",
    ) if autonomous else None
    grant_id = permissions.authorize(
        action_payload,
        human_only=not autonomous,
        validate_live=validate_live,
        session_scope=session_scope,
    )

    with W._lock:
        validate_live()
        target = work_folders.create("projects", name)
        git_ok = False
        branch = ""
        if init_git:
            git_bin = os.environ.get("HARNESS_GIT") or shutil.which("git")
            if git_bin:
                cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
                try:
                    subprocess.run([git_bin, "init"], cwd=str(target), check=True, capture_output=True, timeout=15, creationflags=cflags)
                    # 设置仓库本地兜底签名（仅当未配全局签名时避免初始 commit 失败，绝不修改用户全局 gitconfig）
                    r_em = subprocess.run([git_bin, "config", "user.email"], cwd=str(target), capture_output=True, text=True, timeout=5, creationflags=cflags)
                    if r_em.returncode != 0 or not (r_em.stdout or "").strip():
                        subprocess.run([git_bin, "config", "user.email", "modot@local"], cwd=str(target), capture_output=True, timeout=5, creationflags=cflags)
                    r_nm = subprocess.run([git_bin, "config", "user.name"], cwd=str(target), capture_output=True, text=True, timeout=5, creationflags=cflags)
                    if r_nm.returncode != 0 or not (r_nm.stdout or "").strip():
                        subprocess.run([git_bin, "config", "user.name", "Modot"], cwd=str(target), capture_output=True, timeout=5, creationflags=cflags)
                    readme = target / "README.md"
                    if not readme.exists():
                        body_lines = [f"# {name}", ""]
                        if description:
                            body_lines.append(description)
                            body_lines.append("")
                        readme.write_text("\n".join(body_lines), encoding="utf-8")
                    subprocess.run([git_bin, "add", "."], cwd=str(target), check=True, capture_output=True, timeout=10, creationflags=cflags)
                    subprocess.run([git_bin, "commit", "-m", "chore: init project"], cwd=str(target), check=True, capture_output=True, timeout=15, creationflags=cflags)
                    r_br = subprocess.run([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(target), capture_output=True, text=True, timeout=5, creationflags=cflags)
                    branch = (r_br.stdout or "").strip() if r_br.returncode == 0 else "main"
                    git_ok = True
                except Exception:
                    git_ok = False
        proj = projects.open_folder(str(target), True, owned=True)
        return dict(
            ok=True,
            projectId=proj["id"],
            name=proj["name"],
            path=str(target),
            gitInitialized=git_ok,
            branch=branch,
            autonomousApproved=autonomous,
            **({"approvalRefs": [grant_id]} if grant_id else {}),
        )


def relay(source_id, args, sv, validate_live):
    """Send a collaborative follow-up message to another ordinary conversation with strict cross-project approval."""
    from . import permissions, project_download

    allowed = {"conversation_id", "message", "cross_project", "mode", "rework"}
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
    rework_flag = args.get("rework", False)
    if type(rework_flag) is not bool:
        raise W.Problem("invalid_arguments", "rework 必须是布尔值")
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
    if isinstance(target_thread, dict) and target_thread.get("subtaskOf"):
        _denied(
            "目标会话属于一次性隔离子任务（subtask），仅支持单轮执行且不支持发送后续消息或多轮讨论；"
            "如需多轮对话、多模型内部讨论或持续跟进返工，请改用 modot_fork_conversation（或 fork_conversation）新建左栏可见的协同会话"
        )
    if not _ordinary(target_thread):
        _denied("目标会话不存在或不是普通可对话会话")
    if target_thread.get("archived"):
        raise W.Problem("archived_conversation", "目标会话已归档，无法发送协同消息", 409)
    if target_thread.get("supervisorPaused"):
        raise W.Problem(
            "supervisor_paused",
            "用户已人工接管该子会话，自动监督与打回已暂停；等待用户恢复监督后再发送",
            409,
        )
    source_pid = source_thread.get("projectId") or None
    target_pid = target_thread.get("projectId") or None
    if target_pid and not _active_project(data, target_pid):
        _denied("目标会话所属项目已不可用")
    actual_cross = target_pid != source_pid
    autonomous_cross = permissions.allow_autonomous_cross_project()
    if actual_cross and not cross_flag and not autonomous_cross:
        raise W.Problem(
            "cross_project_required",
            "目标会话属于不同项目（或普通无项目会话），跨项目发送必须显式传 cross_project=true 且经用户亲自批准",
            403,
        )
    source_project_name = _project_name(data, source_pid)
    target_project_name = _project_name(data, target_pid)

    # 2. 按权限边界授权：同项目遵循当前档位；跨项目默认 human_only=True，若用户在设置开启「自主跨项目派单」则按当前档位自动放行。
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
    session_scope = None if (actual_cross and not autonomous_cross) else dict(
        kind="conversation-collab",
        target="__cross_project__" if actual_cross else (source_pid or "__projectless__"),
        label="允许本会话自主跨项目新建或驱动协同会话" if actual_cross else "允许本会话在当前项目内新建或转发协同会话",
    )
    grant_id = permissions.authorize(
        action_payload,
        human_only=(actual_cross and not autonomous_cross),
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
        if target_now.get("supervisorPaused"):
            raise W.Problem("supervisor_paused", "审批期间用户已人工接管该子会话，未发送消息", 409)
        if (source_now.get("projectId") or None) != source_pid or (target_now.get("projectId") or None) != target_pid:
            raise W.Problem("scope_changed", "源或目标会话所属项目在审批期间发生变化，请重试", 409)
        if target_pid and not _active_project(latest, target_pid):
            _denied("目标会话所属项目已不可用")
        source_project_name = _project_name(latest, source_pid)
        target_project_name = _project_name(latest, target_pid)
        new_rework_count = int(target_now.get("reworkCount") or 0)
        if rework_flag:
            new_rework_count += 1
            W.change_registry(lambda reg: reg["threads"][target_id].__setitem__("reworkCount", new_rework_count))
        relayed_from = dict(
            conversationId=source_id,
            title=redact(source_now["title"]),
            projectId=source_pid,
            projectName=source_project_name,
            mode="rework" if rework_flag else "relay",
            at=time.time(),
            **({"rework": True, "reworkCount": new_rework_count} if rework_flag else {}),
        )
        effective_message = message
        saved_draft = str(target_now.get("pendingDraftTask") or "").strip()
        if saved_draft:
            effective_message = f"[预设初始任务]\n{saved_draft}\n\n[本次启动指令]\n{message}"
            W.change_registry(
                lambda reg: reg["threads"][target_id].pop("pendingDraftTask", None)
                if target_id in reg.get("threads", {}) else None
            )
        try:
            code, launch = W.conversation_route(
                "POST",
                ["conversations", "threads", target_id, "send"],
                {},
                {"text": effective_message, "mode": delivery_mode},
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
            reworkCount=new_rework_count,
            conversationCard=card,
            **({"approvalRefs": [grant_id]} if grant_id else {}),
        )


def inspect_diff(reader_id, conversation_id, *, max_patch_chars=8000, include_untracked=True):
    """零侵入读取目标会话（含外部 CLI 子会话）绑定 Worktree / 项目目录的实时 Git Diff 摘要与补丁。"""
    from . import cli_engines

    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise W.Problem("invalid_arguments", "请提供目标会话 conversation_id")
    conversation_id = conversation_id.strip()
    data = W.registry()
    if conversation_id == reader_id:
        target = _reader(data, reader_id)
    else:
        target, _ = _pair(reader_id, conversation_id, inherited=False, cross_project=True)

    target_dir = None
    try:
        sc = projects.scope(conversation_id)
        code_res = next(
            (r for r in (sc.get("resources") or []) if r.get("kind") == "code" and r.get("path")),
            None,
        )
        if code_res and Path(code_res["path"]).is_dir():
            target_dir = Path(code_res["path"])
    except Exception:
        pass
    if target_dir is None:
        wr = target.get("workResource")
        if isinstance(wr, dict) and wr.get("path") and Path(wr["path"]).is_dir():
            target_dir = Path(wr["path"])
    if target_dir is None:
        ws = (data.get("workspaces") or {}).get(target.get("workspaceId") or "")
        if isinstance(ws, dict) and ws.get("path") and Path(ws["path"]).is_dir():
            target_dir = Path(ws["path"])
    if target_dir is None:
        return {
            "ok": True,
            "available": False,
            "conversationId": conversation_id,
            "title": redact(target.get("title") or ""),
            "note": "该会话尚未绑定代码仓库或 Worktree 目录。",
        }

    from . import change_history as _CH_INSP

    imported_paths = set(_CH_INSP.imported_paths_for_conversation(conversation_id, str(target_dir)))
    if isinstance(target.get("lastDiffSummary"), dict):
        for prev_f in (target["lastDiffSummary"].get("files") or ()):
            if isinstance(prev_f, dict) and prev_f.get("status") == "imported" and prev_f.get("path"):
                imported_paths.add(str(prev_f["path"]))

    diff_data = cli_engines.collect_worktree_diff(
        target_dir,
        max_patch_chars=max(500, min(int(max_patch_chars or 8000), 32000)),
        include_untracked=bool(include_untracked),
        imported_paths=imported_paths,
    )
    if diff_data.get("available"):
        try:
            summary = {
                "available": True,
                "filesChanged": int(diff_data.get("filesChanged") or 0),
                "added": int(diff_data.get("added") or 0),
                "removed": int(diff_data.get("removed") or 0),
                "branch": str(diff_data.get("branch") or ""),
                "files": list(diff_data.get("files") or [])[:20],
            }
            imp_cnt = int(diff_data.get("importedCount") or 0)
            if imp_cnt > 0:
                summary["importedCount"] = imp_cnt
            W.change_registry(lambda reg: reg["threads"][conversation_id].__setitem__("lastDiffSummary", summary)
                              if conversation_id in reg.get("threads", {}) else None)
        except Exception:
            pass
    elif isinstance(target.get("lastDiffSummary"), dict) and target["lastDiffSummary"].get("available"):
        saved_diff = dict(target["lastDiffSummary"])
        files_changed = int(saved_diff.get("filesChanged") or 0)
        added_n = int(saved_diff.get("added") or 0)
        removed_n = int(saved_diff.get("removed") or 0)
        imp_cnt = int(saved_diff.get("importedCount") or 0)
        if added_n or removed_n or files_changed:
            summary_txt = f"+{added_n} -{removed_n}"
        elif imp_cnt > 0:
            summary_txt = f"引入 {imp_cnt} 个文件"
        else:
            summary_txt = "无改动"
        diff_data = {
            "available": True,
            "source": "workspace_snapshot",
            "branch": str(saved_diff.get("branch") or ""),
            "cwd": str(target_dir),
            "changedCount": files_changed,
            "filesChanged": files_changed,
            "importedCount": imp_cnt,
            "added": added_n,
            "deleted": removed_n,
            "removed": removed_n,
            "summary": summary_txt,
            "files": list(saved_diff.get("files") or [])[:80],
            "note": "当前目录非 Git 仓库，已返回最近一轮工作目录快照差异摘要。",
        }

    return {
        "ok": True,
        "conversationId": conversation_id,
        "title": redact(target.get("title") or ""),
        "engineBinding": target.get("engineBinding"),
        "reworkCount": int(target.get("reworkCount") or 0),
        "supervisorPaused": bool(target.get("supervisorPaused")),
        "path": str(target_dir),
        **diff_data,
    }


def _has_queued_followup(directory):
    """检查会话目录是否存在未消费排队消息或未确认的 pending-after.claimed.json。"""
    if not directory:
        return False
    d = Path(directory)
    if not d.is_dir():
        return False
    try:
        from . import operations

        for pending_path in operations.waiting_inputs(d):
            try:
                rec = W.read(pending_path)
                if isinstance(rec, dict) and rec.get("cancelled"):
                    continue
            except Exception:
                pass
            return True
    except Exception:
        pass
    try:
        if (d / "pending-after.claimed.json").exists() and not (d / "pending-after.result.json").exists():
            return True
    except OSError:
        pass
    return False


def _subtask_row(thread):
    if not isinstance(thread, dict):
        return None
    info = thread.get("subtaskOf")
    if not isinstance(info, dict):
        return None
    parent_id, task_id = info.get("parentId"), info.get("taskId")
    if not parent_id or not task_id:
        return None
    try:
        from . import subtasks

        return subtasks.load(parent_id, task_id)
    except Exception:
        return None


def _conversation_diagnostics(directory, status, thread=None, *, events=None):
    """汇总目标会话的安全实时诊断视图：队列态、待审批摘要、耗时、最近动作、why/error/outcome 与子任务状态。"""
    from . import permissions, subtasks

    status = status if isinstance(status, dict) else {}
    run = status.get("run_id")
    raw_active = bool(status.get("active"))
    awaiting = bool(run and raw_active and permissions.waiting_for_run(run))
    pending_approvals = []
    if awaiting and run:
        try:
            pending_approvals = permissions.pending_approvals_for_run(run) or []
        except Exception:
            pending_approvals = []

    sub_row = _subtask_row(thread)
    sub_active = bool(sub_row and sub_row.get("state") in subtasks.ACTIVE)
    has_queued = _has_queued_followup(directory)
    queued_pending = (not raw_active) and (sub_active or has_queued)
    effective_active = raw_active or queued_pending
    phase = "queued" if queued_pending else _safe_live_phase(status, awaiting)

    saved = {}
    if directory and Path(directory).is_dir():
        try:
            saved = W.read(Path(directory) / "session.json") or {}
        except Exception:
            saved = {}
    saved_matches = bool(
        isinstance(saved, dict)
        and (not run or not saved.get("run_id") or saved.get("run_id") == run)
    )
    diag_run = run or (saved.get("run_id") if saved_matches else None)

    scan_rows = events
    if scan_rows is None and directory:
        ev_path = Path(directory) / "events.jsonl"
        if ev_path.is_file():
            try:
                rows, _, _ = event_index.page(ev_path, tail=True, limit=48, background_verify=False)
                scan_rows = list(reversed(rows))
            except Exception:
                scan_rows = []
    scan_rows = scan_rows or []

    last_action = None
    recent_actions = []
    seen_action_keys = set()
    end_why = None
    end_status = None
    last_error = None
    hit_turn_boundary = False
    for event in scan_rows:
        if not isinstance(event, dict):
            continue
        act = event.get("act")
        is_sub = bool(event.get("agent_id") or event.get("childId"))
        if act in ("tool", "action") and event.get("tool") and _main_event(event, run):
            state = event.get("state")
            if not state and "ok" in event:
                state = "completed" if event["ok"] else "failed"
            action = dict(tool=event["tool"], state=state, at=event.get("at"))
            if event.get("action_id"):
                action.update(actionId=event["action_id"], runId=run)
            if last_action is None:
                last_action = dict(action)
            dedupe_key = event.get("action_id") or (event["tool"], event.get("at"), state)
            if dedupe_key not in seen_action_keys and len(recent_actions) < 6:
                seen_action_keys.add(dedupe_key)
                recent_actions.append(dict(
                    tool=event["tool"],
                    state=state,
                    at=event.get("at"),
                    **({"actionId": event["action_id"]} if event.get("action_id") else {}),
                ))
            continue
        if is_sub:
            continue
        ev_run = event.get("run_id")
        if diag_run and ev_run and ev_run != diag_run:
            hit_turn_boundary = True
            continue
        if not hit_turn_boundary:
            if act == "end" and end_status is None:
                if isinstance(event.get("status"), str) and event["status"].strip():
                    end_status = event["status"].strip()
                if isinstance(event.get("why"), str) and event["why"].strip():
                    end_why = event["why"].strip()
            elif act == "error" and last_error is None:
                raw_ev_err = event.get("error") or event.get("text")
                if isinstance(raw_ev_err, str) and raw_ev_err.strip():
                    last_error = raw_ev_err.strip()
            elif act == "user":
                hit_turn_boundary = True

    outcome = status.get("outcome")
    if not outcome and saved_matches and isinstance(saved.get("status"), str) and saved["status"].strip():
        outcome = saved["status"].strip()
    if not outcome and end_status:
        outcome = end_status
    if not outcome and sub_row:
        sub_res_st = (sub_row.get("result") or {}).get("status") if isinstance(sub_row.get("result"), dict) else None
        if isinstance(sub_res_st, str) and sub_res_st.strip():
            outcome = sub_res_st.strip()
        elif sub_row.get("state") not in subtasks.ACTIVE:
            outcome = str(sub_row.get("state") or "")

    raw_why = None
    if saved_matches and isinstance(saved.get("why"), str) and saved["why"].strip():
        raw_why = saved["why"].strip()
    elif end_why:
        raw_why = end_why
    elif sub_row and isinstance(sub_row.get("reason"), str) and sub_row["reason"].strip():
        raw_why = sub_row["reason"].strip()
    why = redact(raw_why[:300]) if raw_why else None

    raw_err = last_error
    if not raw_err and not effective_active and why:
        low_out = str(outcome or "").lower()
        low_st = str(status.get("state") or "").lower()
        if low_out in {"failed", "error", "interrupted", "stuck", "blocked"} or low_st in {"failed", "error", "interrupted", "stuck"}:
            raw_err = raw_why
    error = redact(raw_err[:300]) if raw_err else None

    elapsed_sec = None
    started = status.get("started")
    if effective_active:
        if isinstance(started, (int, float)) and started > 0:
            elapsed_sec = round(max(0.0, time.time() - float(started)), 1)
        elif sub_row and isinstance(sub_row.get("created"), (int, float)) and sub_row["created"] > 0:
            elapsed_sec = round(max(0.0, time.time() - float(sub_row["created"])), 1)
    else:
        finished = status.get("finished_at") or status.get("updated")
        if isinstance(started, (int, float)) and started > 0 and isinstance(finished, (int, float)) and finished >= started:
            elapsed_sec = round(max(0.0, float(finished) - float(started)), 1)

    subtask_info = None
    if sub_row:
        subtask_info = {
            "id": sub_row.get("id"),
            "state": sub_row.get("state"),
            "reason": redact(str(sub_row.get("reason") or "")[:300]),
        }

    return {
        "active": effective_active,
        "phase": phase,
        "awaitingApproval": awaiting,
        "pendingApprovals": pending_approvals,
        "queued": queued_pending,
        "outcome": redact(str(outcome)[:120]) if outcome else None,
        "why": why,
        "error": error,
        "elapsedSec": elapsed_sec,
        "lastAction": last_action,
        "recentActions": list(reversed(recent_actions)) if recent_actions else [],
        "subtask": subtask_info,
    }


def wait_for_conversations(
    reader_id,
    conversation_ids,
    *,
    timeout_ms=WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS,
    wait_all=False,
    validate_live=None,
):
    """事件唤醒等待一组子会话完成或进入待审批/待人工状态（零 Token 消耗，不需模型轮询）。"""
    from .tools import current_stop

    if not isinstance(conversation_ids, list) or not (1 <= len(conversation_ids) <= 8):
        raise W.Problem("invalid_arguments", "conversation_ids 须为 1~8 个会话 ID 列表")
    ids = []
    for cid in conversation_ids:
        if not isinstance(cid, str) or not cid.strip():
            raise W.Problem("invalid_arguments", "conversation_ids 包含无效会话 ID")
        c = cid.strip()
        if c not in ids:
            _pair(reader_id, c, inherited=False, cross_project=True)
            ids.append(c)
    raw_timeout = (
        WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS
        if timeout_ms is None
        else int(timeout_ms or WAIT_CONVERSATIONS_DEFAULT_TIMEOUT_MS)
    )
    bound_ms = max(500, min(raw_timeout, WAIT_CONVERSATIONS_MAX_TIMEOUT_MS))
    started = time.monotonic()
    deadline = started + (bound_ms / 1000.0)

    def _check_parent_live():
        stop = current_stop()
        if stop and stop():
            return "parent_stopped"
        if validate_live is not None:
            try:
                validate_live()
            except Exception as exc:
                return getattr(exc, "code", None) or "parent_stopped"
        return None

    def _snapshot():
        reg = W.registry()
        rows = []
        for cid in ids:
            th = (reg.get("threads") or {}).get(cid) or {}
            d = RuntimeView()._resolve_sid(cid)
            st = runtime.status(d) if d else {}
            diag = _conversation_diagnostics(d, st, th)
            phase = diag["phase"]
            done_or_blocked = (not diag["active"]) or phase in {"waiting_approval", "needs_human"}
            row = {
                "conversationId": cid,
                "title": redact(th.get("title") or cid),
                "engineBinding": th.get("engineBinding"),
                "livePhase": phase,
                "active": diag["active"],
                "settled": done_or_blocked,
                "reworkCount": int(th.get("reworkCount") or 0),
                "supervisorPaused": bool(th.get("supervisorPaused")),
                "lastDiffSummary": th.get("lastDiffSummary"),
                "latestReplyPreview": _latest_public_preview(d),
            }
            if diag.get("outcome"):
                row["outcome"] = diag["outcome"]
            if diag.get("why"):
                row["why"] = diag["why"]
            if diag.get("error"):
                row["error"] = diag["error"]
            if diag.get("elapsedSec") is not None:
                row["elapsedSec"] = diag["elapsedSec"]
            if diag.get("lastAction"):
                row["lastAction"] = diag["lastAction"]
            if diag.get("pendingApprovals"):
                row["pendingApproval"] = diag["pendingApprovals"][0]
                row["pendingApprovals"] = diag["pendingApprovals"]
                if diag["pendingApprovals"][0].get("expiresAt") is not None:
                    row["expiresAt"] = diag["pendingApprovals"][0]["expiresAt"]
            if diag.get("subtask"):
                row["subtask"] = diag["subtask"]
            rows.append(row)
        return rows

    statuses = _snapshot()
    timed_out = False
    parent_stopped_reason = None
    while True:
        needs_attention = any(s["livePhase"] in {"waiting_approval", "needs_human"} for s in statuses)
        ready = (all(s["settled"] for s in statuses) or needs_attention) if wait_all else any(s["settled"] for s in statuses)
        if ready:
            break
        parent_stopped_reason = _check_parent_live()
        if parent_stopped_reason:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        time.sleep(min(0.35, remaining))
        parent_stopped_reason = _check_parent_live()
        if parent_stopped_reason:
            statuses = _snapshot()
            break
        statuses = _snapshot()

    out = {
        "ok": True,
        "timedOut": timed_out,
        "waitAll": bool(wait_all),
        "elapsedMs": int((time.monotonic() - started) * 1000),
        "statuses": statuses,
    }
    if parent_stopped_reason:
        out["stopped"] = True
        out["reason"] = parent_stopped_reason
    else:
        attention_phases = [s["livePhase"] for s in statuses if s["livePhase"] in {"waiting_approval", "needs_human"}]
        if attention_phases:
            out["needsHumanAttention"] = True
            out["wakeReason"] = "waiting_approval" if "waiting_approval" in attention_phases else attention_phases[0]
    return out


def _latest_public_preview(directory):
    if not directory:
        return None
    path = directory / "events.jsonl"
    if not path.exists():
        return None
    try:
        rows, _, meta = event_index.page(path, tail=True, limit=18, background_verify=False)
        for row in reversed(timeline_events(path, rows, meta)):
            # 严格只取助手公开回复（act == "say"），绝不把用户刚发出的指令原文（act == "user"）回显为子会话回复预览
            if row.get("act") != "say":
                continue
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
            **({"engineBinding": thread["engineBinding"]} if thread.get("engineBinding") else {}),
            **({"reworkCount": int(thread["reworkCount"])} if thread.get("reworkCount") else {}),
            **({"supervisorPaused": True} if thread.get("supervisorPaused") else {}),
            **({"lastDiffSummary": thread["lastDiffSummary"]} if thread.get("lastDiffSummary") else {}),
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
                if isinstance(p, dict) and p.get("id") and not p.get("removed") and p.get("kind") != "subtask"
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


def _live_progress(reader_id, source_id, directory, events, *, thread=None):
    # 仅公开本次运行的任务标题与脱敏工具状态，绝不转发参数、命令、输出或思考正文。
    status = runtime.status(directory)
    run = status.get("run_id")
    if thread is None:
        thread = (W.registry().get("threads") or {}).get(source_id)
    diag = _conversation_diagnostics(directory, status, thread, events=events)
    snapshot = dict(
        state=status.get("state"),
        active=diag["active"],
        phase=diag["phase"],
        awaitingApproval=diag["awaitingApproval"],
    )
    if run:
        snapshot["runId"] = run
    if diag.get("elapsedSec") is not None:
        snapshot["elapsedSec"] = diag["elapsedSec"]
    if diag.get("outcome"):
        snapshot["outcome"] = diag["outcome"]
    if diag.get("why"):
        snapshot["why"] = diag["why"]
    if diag.get("error"):
        snapshot["error"] = diag["error"]
    if diag.get("pendingApprovals"):
        snapshot["pendingApproval"] = diag["pendingApprovals"][0]
        snapshot["pendingApprovals"] = diag["pendingApprovals"]
        if diag["pendingApprovals"][0].get("expiresAt") is not None:
            snapshot["expiresAt"] = diag["pendingApprovals"][0]["expiresAt"]
    if diag.get("subtask"):
        snapshot["subtask"] = diag["subtask"]
    if diag.get("lastAction"):
        snapshot["lastAction"] = diag["lastAction"]
    if diag.get("recentActions"):
        snapshot["recentActions"] = diag["recentActions"]
    main_events = [row for row in events if _main_event(row, run)]
    checkouts = _checkout_progress(reader_id, source_id, run)
    if checkouts:
        snapshot.update(checkouts)
        if task := _run_task(directory, status, main_events):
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


def _wait_for_progress(path, wait_ms, *, thread=None, validate_live=None):
    """原生宿主等待：等待目标会话完成当前轮、需要人工介入或产出新公开答复，避免模型用 shell sleep 轮询。"""
    from . import permissions, subtasks
    from .tools import current_stop

    def _is_queued(dir_path):
        sub_row = _subtask_row(thread)
        if sub_row and sub_row.get("state") in subtasks.ACTIVE:
            return True
        return _has_queued_followup(dir_path)

    def _parent_stopped():
        stop = current_stop()
        if stop and stop():
            return True
        if validate_live is not None:
            try:
                validate_live()
            except Exception:
                return True
        return False

    started = time.monotonic()
    directory = path.parent
    status = runtime.status(directory)
    run = status.get("run_id")
    awaiting = bool(run and status.get("active") and permissions.waiting_for_run(run))
    eff_active = bool(status.get("active")) or _is_queued(directory)
    if not eff_active or awaiting or status.get("state") in {"needs_human", "waiting_approval"}:
        return dict(waitedMs=0, reason="settled", stillActive=eff_active)
    initial_reply_offset = _latest_reply_offset(path)
    deadline = started + (wait_ms / 1000.0)
    reason = "timeout"
    while True:
        if _parent_stopped():
            reason = "stopped"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            reason = "timeout"
            break
        time.sleep(min(0.25, remaining))
        if _parent_stopped():
            reason = "stopped"
            break
        status = runtime.status(directory)
        run = status.get("run_id")
        eff_active = bool(status.get("active")) or _is_queued(directory)
        if not eff_active:
            reason = "completed"
            break
        awaiting = bool(run and status.get("active") and permissions.waiting_for_run(run))
        if awaiting or status.get("state") in {"needs_human", "waiting_approval"}:
            reason = "waiting_human"
            break
        if _latest_reply_offset(path) > initial_reply_offset:
            reason = "new_reply"
            break
    status = runtime.status(directory)
    eff_active = bool(status.get("active")) or _is_queued(directory)
    return dict(
        waitedMs=int(round((time.monotonic() - started) * 1000)),
        reason=reason,
        stillActive=eff_active,
    )


def read(reader_id, conversation_id=None, *, before=None, generation=None, position=None, offset=0,
         inherited=False, cross_project=False, wait_ms=0, validate_live=None):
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
        wait_info = _wait_for_progress(path, wait_ms, thread=source, validate_live=validate_live)
    latest = (
        not inherited
        and before is None
        and position is None
        and (bool(source.get("projectId")) or cross_project or wait_ms > 0 or bool(source.get("handoffFrom")) or bool(source.get("subtaskOf")))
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
            events.extend(row for row in reversed(rows) if row.get("act") in ("tool", "action", "task_input", "end", "error", "user"))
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
    progress = _live_progress(reader_id, conversation_id, path.parent, events, thread=source) if latest else None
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
