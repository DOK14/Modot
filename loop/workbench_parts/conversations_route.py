"""Projectless conversation public routes (/api/v2/conversations/threads/...)."""

from __future__ import annotations

import sys
import uuid
from contextlib import ExitStack
from pathlib import Path

from ..windows_paths import io_path, resolve_path


def _wb():
    return sys.modules["loop.workbench"]


def conversation_route(
    method, parts, q, b, sv, *, scheduled_start=False, managed_child=False, fork_origin=None,
    handoff_origin=None, relayed_from=None,
):
    """Projectless public view; private execution directories never grant resources."""
    if len(parts) < 2 or parts[1] != "threads":
        raise _wb().Problem("not_found", "没有这个对话接口", 404)

    # 只展示会话可见的摘要和运行状态，持久结构另由宿主维护。
    def public(item):
        return dict(
            {
                key: item[key]
                for key in (
                    "id",
                    "title",
                    "taskId",
                    "kind",
                    "created",
                    "archived",
                    "deletionPending",
                    "runtime",
                    "readonlyEvidence",
                    "questionOf",
                    "discussionOf",
                    "forkOf",
                    "handoffFrom",
                    "subtaskOf",
                    "scheduledPlanId",
                    "scheduledWaiting",
                    "eventCursor",
                    "engineBinding",
                    "reworkCount",
                    "supervisorPaused",
                    "lastDiffSummary",
                )
                if key in item
            },
            workspaceId=None,
            projectId=item.get("projectId"),
            projectName=item.get('projectName'),
            pinned=item.get('pinned',False),
            organizationRevision=item.get('organizationRevision',1),
        )

    if len(parts) >= 4:
        if parts[3:] == ["delete"] and method == "POST":
            try:
                from .. import cli_warm_pool as _cwp_del
                _cwp_del.close_conversation_everywhere(parts[2], graceful=False)
            except Exception:
                pass
            child_ids = []
            try:
                child_ids = [
                    tid
                    for tid, t in (_wb().registry().get("threads") or {}).items()
                    if isinstance(t, dict)
                    and isinstance(t.get("subtaskOf"), dict)
                    and t["subtaskOf"].get("parentId") == parts[2]
                ]
            except Exception:
                child_ids = []
            from .. import archived_conversations

            code, deleted_res = archived_conversations.delete(parts[2], b)
            if code == 200:
                try:
                    from .. import media_stream

                    media_stream.revoke_conversation(parts[2])
                    for child_id in child_ids:
                        media_stream.revoke_conversation(child_id)
                except Exception:
                    pass
            return code, deleted_res
        from .. import projects

        question = projects.conversation(parts[2])
        if (
            method == "POST"
            and len(parts) == 8
            and parts[3] == "artifacts"
            and parts[5] == "versions"
            and parts[7] == "video-ticket"
        ):
            if not isinstance(b, dict) or (set(b) - {"_request_id"}):
                raise _wb().Problem("invalid_arguments", "视频流票据请求包含未知字段")
            from .. import artifacts, media_stream

            meta = artifacts.resolve_video_version(parts[2], parts[4], parts[6])
            with _wb()._lock:
                artifacts.artifact(parts[2], parts[4])
                ticket = media_stream.issue_ticket(
                    meta["path"],
                    conversation_id=parts[2],
                    kind="artifact",
                    file_name=meta["fileName"],
                    mime=meta["mime"],
                    artifact_id=parts[4],
                    stop_at=_wb().home() / "artifacts",
                )
            return 200, ticket
        if method == "GET" and parts[3:] == ["atlas-preview"]:
            from .. import native_atlas_preview

            return 200, native_atlas_preview.get(question["id"], q, page_chars=_wb()._ATLAS_PAGE_CHARS)
        if method == "POST" and parts[3:] in (["atlas-preview", "publish"], ["atlas-preview", "annotation"]):
            from .. import native_atlas_preview

            return 200, native_atlas_preview.update(question["id"], parts[4], b)
        if method == "POST" and parts[3:] == ["atlas-preview", "baseline"]:
            from .. import atlas_annotations, native_atlas

            if not isinstance(b, dict) or set(b) - {"resourceId", "scopeRevision", "title", "_request_id"}:
                raise _wb().Problem("atlas_arguments", "图谱基线请求包含未知字段")
            auth = native_atlas.authority(question["id"], b.get("resourceId"), b.get("scopeRevision"))
            return 200, atlas_annotations.pin_baseline(auth, b.get("title"))
        if parts[3:] == ["atlas-preview", "sidecar"] and method in ("GET", "POST"):
            from .. import atlas_aside, atlas_sidecar, native_atlas, native_atlas_preview

            params = native_atlas_preview._query_args(q) if method == "GET" else b
            allowed = {"resourceId", "scopeRevision"}
            if method == "GET":
                allowed.add("details")
            elif isinstance(params, dict):
                allowed.update(("action", "_request_id"))
                if params.get("action") == "ask":
                    allowed.update(("path", "question", "revision"))
                elif params.get("action") == "cancelQuestion":
                    allowed.add("id")
                elif params.get("action") == "annotate":
                    allowed.add("target")
            if not isinstance(params, dict) or set(params) - allowed:
                raise _wb().Problem("atlas_arguments", "图谱副核心请求包含未知字段")
            auth = native_atlas.authority(question["id"], params.get("resourceId"), params.get("scopeRevision"))
            if method == "GET":
                return 200, atlas_sidecar.status(auth, details=params.get("details") == "1")
            action = params.get("action")
            if action == "ask":
                atlas_aside.ask(auth, params.get("path"), params.get("question"), params.get("revision"))
                return 200, atlas_sidecar.status(auth, details=True)
            if action == "cancelQuestion":
                atlas_aside.cancel(auth, params.get("id"))
                return 200, atlas_sidecar.status(auth, details=True)
            if action == "annotate":
                try:
                    return 200, atlas_sidecar.maybe_schedule(auth, mode="targeted", target=params.get("target"), force=True)
                except ValueError as error:
                    raise _wb().Problem("atlas_arguments", str(error)) from error
            if "target" not in params:
                if action == "refresh":
                    return 200, atlas_sidecar.maybe_schedule(auth, force=True)
                if action == "cancel":
                    return 200, atlas_sidecar.cancel(auth)
            raise _wb().Problem("atlas_arguments", "请选择刷新、停止或补充图谱白话")
        if parts[3:] == ["fork"]:
            from .. import shared_conversations as shared
            return shared.route(parts[2], method, q, sv, b)
        if len(parts) == 4 and parts[3] == "discussions":
            from .. import discussions

            return discussions.route(parts[2], method, b, q, sv)
        if parts[3] == "integrations":
            from .. import integrations

            return integrations.route(parts[2], parts[4:], method, b, q, sv)
        if parts[3] == "subtasks":
            from .. import subtasks

            return subtasks.route(parts[2], parts[4:], method, b, sv)
        if question.get("subtaskOf") and method != "GET" and parts[3] != "questions":
            raise _wb().Problem("managed_child", "子任务会话只供审查，请从父任务控制", 403)
        if parts[3:] in (["rewind"], ["rewind", "undo"]):
            if method != "POST":
                raise _wb().Problem("invalid_method", "此撤回接口需要 POST", 405)
            from .. import turn_rewind

            if parts[3:] == ["rewind"]:
                return turn_rewind.rewind_route(question, b, sv)
            return turn_rewind.undo_route(question, b, sv)
        if parts[3:] == ["permissions"]:
            from .. import permissions
            if method == "GET":
                return permissions.read_view(q, parts[2])
            if method == "POST":
                if any(question.get(key) for key in ("archived", "readonlyEvidence", "scheduledPlanId", "scheduledRun")):
                    raise _wb().Problem("permission_managed", "该会话的权限由其来源管理", 403)
                updated = permissions.change_preset(b, parts[2])
                try:
                    from .. import media_stream

                    media_stream.revoke_conversation(parts[2])
                except Exception:
                    pass
                return 200, updated
        if len(parts)==4 and parts[3]=='organization' and method=='POST':
            from .. import conversation_organization
            return 200,conversation_organization.configure(parts[2],b)
        if len(parts) >= 4 and parts[3] == "memory":
            from .. import memory_service
            return memory_service.route(method, parts[4:], q, b, parts[2])
        if parts[3:] == ["context", "evidence"] and method == "GET":
            from .. import context_evidence

            return 200, context_evidence.page(parts[2], q, sv)
        if parts[3:] == ["context", "compact"] and method == "POST":
            from .. import context_inspection

            return context_inspection.compact_route(parts[2], b, sv)
        if len(parts) == 4 and parts[3] == "context":
            from .. import context_inspection

            return context_inspection.route(parts[2], method, b, q, sv)
        if parts[3] == "delegations":
            from .. import delegations

            return delegations.route(parts[2], parts[4:], method, b, sv)
        if len(parts) == 4 and parts[3] == "execution":
            from .. import execution_policy

            return execution_policy.route(parts[2], method, b, sv)
        if (
            question.get("readonlyEvidence")
            and parts[3]
            in {
                "scope",
                "attachments",
                "artifacts",
                "previews",
                "agent-debuggers",
                "questions",
            }
            and method != "GET"
        ):
            raise _wb().Problem(
                "readonly_question",
                "证据追问固定只读；请在普通会话提出新的执行要求",
                403,
            )
        if len(parts) == 4 and parts[3] == "questions" and method == "POST":
            from .. import evidence_questions

            return evidence_questions.create(parts[2], b, sv)
        if parts[3] == "corrections":
            from .. import corrections

            return corrections.route(parts[2], parts[4:], method, q, b, sv)
        if parts[3] == "delivery":
            from .. import delivery_review

            return delivery_review.route(parts[2], parts[4:], method, q, b, sv)
        if parts[3] == "restorations":
            from .. import restorations

            return restorations.route(parts[2], parts[4:], method, b, q)
    if len(parts) == 4 and parts[3] == 'test-workroom':
        from .. import test_workroom, projects
        thread=projects.conversation(parts[2])
        directory=sv._resolve_sid(thread['id'])
        state=_wb().read(Path(directory)/'session.json') if directory else {}
        task=(state.get('taskInput') or {}).get('id')
        if not task:raise _wb().Problem('scenario_scope','当前会话还没有任务场景',409)
        ws_path = _wb().registry()["workspaces"].get(thread.get("workspaceId"), {}).get("path")
        if method == 'GET':return 200,test_workroom.manage(thread['id'],task,workspace_path=ws_path)
        if method == 'POST':
            if thread.get('readonlyEvidence'):raise _wb().Problem('readonly_evidence','历史审查不可保存场景',403)
            if set(b)-{'operation','scenario_id','version','definition','expected_version','_request_id'}:raise _wb().Problem('scenario_arguments','未声明的场景参数')
            return 200,test_workroom.manage(thread['id'],task,**{k:v for k,v in b.items() if k!='_request_id'},workspace_path=ws_path)
    if len(parts) == 4 and parts[3] == "locations" and method == "GET":
        from .. import session_folders

        return 200, session_folders.conversation_locations(parts[2])
    if len(parts) == 4 and parts[3] == "usage" and method == "GET":
        from .. import cost, projects

        projects.conversation(parts[2])
        directory = sv._resolve_sid(parts[2])
        if directory is None:
            raise _wb().Problem("not_found", "会话运行目录不存在", 404)
        return 200, cost.conversation_breakdown(parts[2], directory, include_by_run=True)
    if len(parts) >= 4 and parts[3] == "artifacts":
        from .. import artifacts, projects

        projects.conversation(parts[2])
        code, result = artifacts.route(parts[2], parts[4:], method, q, b, sv)
        if (
            code == 200
            and method == "POST"
            and len(parts) == 6
            and parts[5] == "permission"
            and isinstance(b, dict)
            and b.get("permission") == "none"
        ):
            try:
                from .. import media_stream

                media_stream.revoke_artifact(parts[2], parts[4])
            except Exception:
                pass
        return code, result
    if len(parts) >= 4 and parts[3] == "progress":
        from .. import progress

        return progress.route(parts[2], parts[4:], method, q, sv)
    if len(parts) >= 4 and parts[3] == "evidence":
        from .. import evidence

        return evidence.route(parts[2], parts[4:], method, q, sv)
    if len(parts) >= 4 and parts[3] == "agent-debuggers":
        from .. import debugging

        return debugging.route(parts[2], parts[4:], method)
    if len(parts) >= 4 and parts[3] == "previews":
        from .. import previews

        return previews.route(parts[2], parts[4:], method, b,q)
    if len(parts) >= 4 and parts[3] == "changes":
        from .. import change_history
        return change_history.route(parts[2], parts[4:], method, q)
    if len(parts) == 4 and parts[3] == "project-activity" and method in {"GET", "POST"}:
        from .. import project_activity

        return project_activity.route(parts[2], method, q, b)
    if len(parts) >= 4 and parts[3] == "project-work":
        from .. import project_work

        return project_work.route(parts[2], parts[4:], method, b, sv, q)
    if len(parts) == 6 and parts[3] == "project-processes" and parts[5] == "stop" and method == "POST":
        from .. import project_processes

        projects.conversation(parts[2])
        return 200, project_processes.stop(parts[2], parts[4])
    if len(parts) >= 4 and parts[3] == "change-ranges":
        from .. import change_ranges
        return change_ranges.route(parts[2], parts[4:], method, q)
    if (
        len(parts) == 6
        and parts[3] == "code-operations"
        and parts[5] == "output"
        and method == "GET"
    ):
        from ..evidence_targets import check_output

        return 200, check_output(
            parts[2],
            parts[4],
            int((q.get("after") or ["0"])[0]),
            (q.get("evidenceRevision") or [None])[0],
            sv,
        )

    if len(parts) == 2 and method == "GET":
        rows = []
        data=_wb().registry()
        has_scheduled = any(
            item.get("projectless") and item.get("scheduledPlanId")
            for item in data["threads"].values()
        )
        waiting_by_plan = {}
        if has_scheduled:
            from .. import scheduled_tasks
            waiting_by_plan = scheduled_tasks.waiting_map(sv)
        for item in data["threads"].values():
            if not item.get("projectless"):
                continue
            d = None if item.get("deletionPending") else sv._resolve_sid(item["id"])
            from ..discussions import event_cursor

            counted = event_cursor(d) if d else None
            plan_id = item.get("scheduledPlanId")
            rows.append(
                public(
                    dict(
                        item,
                        projectName=data.get('projects',{}).get(item.get('projectId'),{}).get('name'),
                        eventCursor=counted,
                        scheduledWaiting=waiting_by_plan.get(plan_id) if plan_id else None,
                        runtime=_wb().RT.status(d)
                        if d
                        else {"state": "unknown", "active": False},
                    )
                )
            )
        return 200, {
            "threads": sorted(rows, key=lambda row: row.get("created", 0), reverse=True)
        }
    if len(parts) == 3 and method == "GET":
        data = _wb().registry()
        item = data["threads"].get(parts[2])
        if not item or not item.get("projectless"):
            raise _wb().Problem("not_found", "对话不存在", 404)
        d = None if item.get("deletionPending") else sv._resolve_sid(item["id"])
        from ..discussions import event_cursor

        counted = event_cursor(d) if d else None
        plan_id = item.get("scheduledPlanId")
        waiting_info = None
        if plan_id:
            from .. import scheduled_tasks
            waiting_info = scheduled_tasks.waiting_for_plan(plan_id, sv)
        return 200, public(
            dict(
                item,
                projectName=data.get("projects", {}).get(item.get("projectId"), {}).get("name"),
                eventCursor=counted,
                scheduledWaiting=waiting_info,
                runtime=_wb().RT.status(d) if d else {"state": "unknown", "active": False},
            )
        )
    if len(parts) == 2 and method == "POST":
        from .. import permissions
        initial_permissions = None if managed_child else permissions.new_chat_profile(b)
        pid=b.get("projectId")
        mode = b.get("worktreeMode", "auto" if pid and not managed_child else "local")
        if mode not in ("auto", "local", "manual"):
            raise _wb().Problem("invalid_worktree_mode", "请选择自动、原目录或独立工作树")
        if fork_origin is not None:
            from .. import managed_checkouts, projects
            parent_thread = projects.conversation(fork_origin["conversationId"])
            inherited = permissions.profile(parent_thread["id"])
            initial_permissions = dict(mode=inherited["mode"], sandboxMode=inherited["sandboxMode"],
                                       sandboxDraft=inherited.get("sandboxDraft", False), revision=1)
        elif handoff_origin is not None:
            from .. import projects
            parent_thread = projects.conversation(handoff_origin["conversationId"])
            if (pid or None) == (parent_thread.get("projectId") or None) or permissions.inherit_parent_permission():
                inherited = permissions.profile(parent_thread["id"])
                initial_permissions = dict(mode=inherited["mode"], sandboxMode=inherited["sandboxMode"],
                                           sandboxDraft=inherited.get("sandboxDraft", False), revision=1)
        if 'workFolder' in b and type(b['workFolder']) is not bool:
            raise _wb().Problem('invalid_path', '工作目录选项无效')
        if pid:
            from ..projects import project
            project(pid, active=True)
        own = None
        if not pid and b.get('workFolder') is True:
            from ..work_folders import conversation_resource
            own = conversation_resource()
        with ExitStack() as pending:
            # 多仓分叉在子会话登记全部检出后才算完成，之前任一仓失败都撤销本次新建的树。
            fork_roots = managed_checkouts.fork_checkouts(parent_thread, pending) if pid and fork_origin else None
            parent = _wb().home() / "conversations"
            io_path(parent).mkdir(exist_ok=True)
            directory = parent / uuid.uuid4().hex
            io_path(directory).mkdir()
            if not resolve_path(directory).is_relative_to(resolve_path(_wb().home())):
                raise _wb().Problem("invalid_path", "内部对话目录超出应用数据范围", 403)
            w = _wb().register(str(directory), kind="conversation")
            code, item = _wb().route(
                "POST",
                "/api/v2/workspaces/" + w["id"] + "/threads",
                q,
                {"title": b.get("title") or "新对话", "kind": "discussion"},
                sv,
                True,
            )
            if code != 200:
                return code, item
            item["projectless"] = True
            item["projectId"] = pid or None
            from .. import cli_engines as _ce
            norm_engine = _ce.normalize_engine_binding(b.get("engineBinding")) if isinstance(b, dict) else None
            if norm_engine:
                item["engineBinding"] = norm_engine
            if initial_permissions is not None:
                permissions.save_new_chat_profile(item["id"], initial_permissions)
            if fork_origin is not None:
                item["forkOf"] = fork_origin
            if handoff_origin is not None:
                item["handoffFrom"] = handoff_origin

            def bind_project(data):
                thread = data["threads"][item["id"]]
                if norm_engine:
                    thread["engineBinding"] = norm_engine
                if fork_origin is not None:
                    thread["forkOf"] = fork_origin
                if handoff_origin is not None:
                    thread["handoffFrom"] = handoff_origin
                owner = data.get('projects', {}).get(pid, {})
                root = owner.get('resources', {}).get(owner.get('folderResourceId'), {})
                if fork_roots is not None:
                    ids = list(fork_roots)
                else:
                    ids = [root['id']] if root.get('kind') == 'code' else []
                if own:
                    thread['workResource'] = own
                    ids.append(own['id'])
                thread.update(projectless=True, projectId=pid or None, resourceIds=ids)
                if pid:
                    thread['worktreeMode'] = mode
                fork_session_dir = None
                for origin, binding in (fork_roots or {}).items():
                    if binding:
                        sdir = binding.pop("_sessionDir", None)
                        if sdir and fork_session_dir is None:
                            fork_session_dir = sdir
                        managed_checkouts._bind(thread, origin, binding, "auto", primary=origin == root.get("id"))
                if fork_session_dir and not thread.get("sessionDir"):
                    thread["sessionDir"] = fork_session_dir

            _wb().change_registry(bind_project)
            pending.pop_all()
            if fork_roots:
                from .. import session_folders
                session_folders.refresh_indexes(base=managed_checkouts.checkout_root(), project_id=pid)
            item = public(item)
        return code, item
    if len(parts) >= 4 and parts[3] == 'record':
        from .. import conversation_record, projects

        thread = projects.conversation(parts[2])
        return conversation_record.route(thread, sv._resolve_sid(thread['id']), parts[4:], method, q, b)
    if len(parts) != 4 or parts[-1] not in {
        "events",
        "live",
        "send",
        "resume",
        "stop",
        "archive",
        "scope",
        "attachments",
        "code-operations",
        "local-environment",
        "worktree-session",
        "search-sources",
        "engine",
        "takeover",
        "diff",
    }:
        raise _wb().Problem("not_found", "没有这个对话命令", 404)
    thread = _wb().registry()["threads"].get(parts[2])
    if not thread or not thread.get("projectless"):
        raise _wb().Problem("not_found", "对话不存在", 404)
    if parts[-1] == "engine" and method == "POST":
        from .. import cli_engines as _ce
        if not isinstance(b, dict):
            raise _wb().Problem("invalid_arguments", "引擎配置必须是对象")
        raw_binding = b.get("engineBinding") if "engineBinding" in b else b
        if raw_binding is None or raw_binding == {} or b.get("clear") is True:
            def _clear_engine(data):
                th = data["threads"][thread["id"]]
                old_eb = th.get("engineBinding") if isinstance(th.get("engineBinding"), dict) else {}
                if old_eb.get("kind") == "cli" and old_eb.get("engine") and old_eb.get("externalSessionId"):
                    ext_map = dict(th.get("externalSessions") or {})
                    ext_map[str(old_eb["engine"]).strip().lower()] = str(old_eb["externalSessionId"]).strip()
                    th["externalSessions"] = ext_map
                th.pop("engineBinding", None)
                return th
            updated = _wb().change_registry(_clear_engine)
            return 200, public(updated)
        norm = _ce.normalize_engine_binding(raw_binding)
        if not norm:
            raise _wb().Problem("invalid_arguments", "无效的引擎绑定参数（需指定 kind='api'|'cli' 与 engine）")
        # 按引擎维度持久化 externalSessions，并严禁把 A 引擎的 externalSessionId 串写给 B 引擎
        def _set_engine(data):
            th = data["threads"][thread["id"]]
            old_eb = th.get("engineBinding") if isinstance(th.get("engineBinding"), dict) else {}
            old_eng = str(old_eb.get("engine") or "").strip().lower() if old_eb.get("kind") == "cli" else ""
            old_sid = str(old_eb.get("externalSessionId") or "").strip() if old_eng else ""
            ext_map = {
                str(k).strip().lower(): str(v).strip()
                for k, v in (th.get("externalSessions") or {}).items()
                if str(k).strip() and str(v or "").strip()
            }
            if old_eng and old_sid:
                ext_map[old_eng] = old_sid
            final_eb = dict(norm)
            if final_eb.get("kind") == "cli" and final_eb.get("engine"):
                eng_key = str(final_eb["engine"]).strip().lower()
                req_sid = str(final_eb.get("externalSessionId") or "").strip()
                other_sids = {v for k, v in ext_map.items() if k != eng_key}
                if old_eng and old_eng != eng_key and old_sid:
                    other_sids.add(old_sid)
                # 若前端竞态带入了其他引擎的旧 sessionId，直接丢弃，绝不跨引擎串用
                if req_sid and req_sid in other_sids:
                    final_eb.pop("externalSessionId", None)
                    req_sid = ""
                # 若旧数据里曾发生过跨引擎污染（ext_map[eng_key] 撞了另一引擎），自动自愈清掉污染项
                if ext_map.get(eng_key) and ext_map[eng_key] in other_sids:
                    ext_map.pop(eng_key, None)
                if req_sid:
                    ext_map[eng_key] = req_sid
                elif ext_map.get(eng_key):
                    final_eb["externalSessionId"] = ext_map[eng_key]
                else:
                    final_eb.pop("externalSessionId", None)
            if ext_map:
                th["externalSessions"] = ext_map
            else:
                th.pop("externalSessions", None)
            th["engineBinding"] = final_eb
            return th
        return 200, public(_wb().change_registry(_set_engine))
    if parts[-1] == "takeover" and method == "POST":
        paused = True if not isinstance(b, dict) or "paused" not in b else bool(b.get("paused"))
        def _set_takeover(data):
            data["threads"][thread["id"]]["supervisorPaused"] = paused
            return data["threads"][thread["id"]]
        updated = _wb().change_registry(_set_takeover)
        return 200, dict(public(updated), ok=True, supervisorPaused=paused)
    if parts[-1] == "diff" and method == "GET":
        from .. import shared_conversations
        max_chars = int((q.get("maxPatchChars") or [8000])[0])
        return 200, shared_conversations.inspect_diff(thread["id"], thread["id"], max_patch_chars=max_chars)
    if len(parts) == 4 and parts[3] in {"local-environment", "worktree-session"}:
        from .. import conversation_worktrees

        if method == "POST" and thread.get("scheduledPlanId"):
            raise _wb().Problem("schedule_scope_managed", "请在计划设置里调整定时任务的检出目录", 409)
        return conversation_worktrees.route(thread["id"], parts[3], method, q, b, sv)
    if parts[3:] == ["search-sources"] and method == "GET":
        from .. import search_sources

        return 200, search_sources.listing(thread["id"], sv)
    if parts[-1] == "code-operations" and method == "GET":
        from .. import code_service

        return 200, code_service.operations(
            thread["id"], (q.get("before") or [None])[0]
        )
    if parts[-1] == "attachments":
        from .. import attachments

        code, result = attachments.route(thread["id"], method, b, query=q)
        if code == 200 and method == "POST" and isinstance(b, dict) and b.get("remove"):
            try:
                from .. import media_stream

                media_stream.revoke_conversation(thread["id"])
            except Exception:
                pass
        return code, result
    if parts[-1] == "scope":
        from .. import projects

        if method == "GET":
            if q.get("review") == ["1"] and thread.get("subtaskOf"):
                from ..subtasks import audit_child

                audit_child(thread["id"])
            return 200, projects.scope(thread["id"])
        updated_scope = projects.set_scope(thread["id"], b, sv)
        try:
            from .. import media_stream

            media_stream.revoke_conversation(thread["id"])
        except Exception:
            pass
        return 200, updated_scope
    if parts[-1] == "resume" and method == "POST":
        if thread.get("archived"):
            raise _wb().Problem("archived_conversation", "此对话已归档，请恢复后继续；历史和草稿保留", 409)
        if thread.get("subtaskOf"):
            raise _wb().Problem("managed_child", "子任务会话只供审查，请从父任务控制", 403)
        if thread.get("readonlyEvidence"):
            raise _wb().Problem("readonly_question", "只读证据会话不支持恢复执行", 403)
        d = sv._resolve_sid(thread["id"])
        if not d:
            raise _wb().Problem("not_found", "对话目录不存在", 404)
        checkpoint = _wb().read(d / "session.json")
        current = _wb().RT.read(d)
        target_run = checkpoint.get("run_id") or current.get("run_id")
        if not target_run:
            raise _wb().Problem("not_resumable", "当前会话没有可恢复的运行记录", 409)
        code, result = sv._continue(d, "", user_input=False, restart_run=target_run, allow_paused=True)
        if code != 200:
            raise _wb().Problem(
                result.get("code") or "not_resumable",
                result.get("error") or "当前运行状态无法自动续跑，请直接发送新指令继续",
                code,
            )
        return 200, result
    if parts[-1] == "send" and method == "POST":
        if thread.get('archived'):raise _wb().Problem('archived_conversation','此对话已归档，请恢复后继续；历史和草稿保留',409)
        from .. import projects
        from .. import execution_policy

        chosen_execution = execution_policy.for_send(thread["id"], b)
        b = dict(b, crew=chosen_execution["crew"], executionConfig=chosen_execution)
        if thread.get("readonlyEvidence"):
            b = dict(b, crew="l0", policy="readonly")

        selected_attachments = []
        if "attachmentIds" in b:
            from ..attachments import message_attachments

            selected_attachments = message_attachments(thread["id"], b["attachmentIds"])
        if not str(b.get("text", "")).strip() and not selected_attachments and not b.get("images"):
            raise _wb().Problem("invalid_command", "请输入对话内容或添加附件")
        if (
            b.get("expectedScopeRevision") is not None
            and b["expectedScopeRevision"] != projects.scope(thread["id"])["revision"]
        ):
            raise _wb().Problem(
                "scope_changed", "资料范围已变化，请查看当前范围后重新发送", 409
            )
        if "githubPage" in b:
            from .. import github_workroom

            b["githubPage"] = github_workroom.capture(thread["id"], b["githubPage"])
        # 绝不信任外部 HTTP 请求体伪造的 _relayedFrom，仅接受服务端内部参数 relayed_from。
        b = {k: v for k, v in b.items() if k != "_relayedFrom"}
        if isinstance(relayed_from, dict):
            b["_relayedFrom"] = relayed_from
    w = _wb().workspace(thread["workspaceId"])
    if w.get("kind") != "conversation" or not Path(w["path"]).resolve().is_relative_to(
        (_wb().home() / "conversations").resolve()
    ):
        raise _wb().Problem("invalid_path", "内部对话目录无效", 403)
    code, result = _wb().route(
        method,
        "/api/v2/workspaces/" + w["id"] + "/threads/" + parts[2] + "/" + parts[3],
        q,
        b,
        sv,
        True,
        scheduled_start=scheduled_start,
    )
    if (
        code == 200
        and method == "POST"
        and parts[-1] == "archive"
        and (not isinstance(b, dict) or bool(b.get("archived", True)))
    ):
        try:
            from .. import media_stream

            media_stream.revoke_conversation(parts[2])
        except Exception:
            pass
    return code, result
