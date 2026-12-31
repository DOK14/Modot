"""Bind a scheduled run to a registered checkout and the live conversation API."""

# `scheduled_tasks.py` 用本模块确认计划、登记固定会话和准备某次运行，`projects.py` 用它裁定运行期资源。
from pathlib import Path
import time

from . import permissions, projects, workbench as W
from .conversation_worktrees import common_dir, git_text


# 登记的是规范目录的设备和文件标识。恢复或派发时可发现路径相同、实体已被替换的目录。
def _directory_identity(path):
    try:
        directory = Path(path)
        if directory.resolve(strict=True) != directory or not directory.is_dir():
            raise OSError("directory changed")
        stat = directory.stat()
        return [stat.st_dev, stat.st_ino]
    except (OSError, RuntimeError, ValueError) as error:
        raise W.Problem("schedule_checkout_moved", "计划绑定的目录已移动或不可用", 409) from error


def _owned_checkout(data, target, checkout_id):
    """确认计划时取原会话当前选择，派发时只认已确认的工作树，包括已停放的树。"""
    thread = data["threads"].get(target["checkoutConversationId"], {})
    origin = target["resourceId"]
    if checkout_id is None:
        binding = thread.get("codeWorktrees", {}).get(origin, {})
        available = binding.get("active")
    else:
        binding = next((tree for key, tree in projects.checkout_bindings(thread)
                        if key == origin and tree["id"] == checkout_id), {})
        available = binding.get("active") or binding.get("used")
    if (thread.get("projectId") != target["projectId"] or thread.get("archived") or thread.get("subtaskOf")
            or thread.get("readonlyEvidence") or not available or origin not in thread.get("resourceIds", [])
            or binding.get("projectId") != target["projectId"] or binding.get("sourcePath") != target["originPath"]):
        raise W.Problem("schedule_checkout_changed", "指定会话的工作树登记或授权已失效", 409)
    return binding


def validate_working_directory(raw, *, strict_missing=False):
    """Validate an optional local working directory for a non-project scheduled plan."""
    from . import baseline, local_file_access

    if not isinstance(raw, str) or not raw.strip():
        raise W.Problem("invalid_schedule_target", "工作目录必须是有效的本机绝对目录路径")
    try:
        resolved = local_file_access._local_path(raw.strip())
    except W.Problem as error:
        if error.code == "network_path":
            raise W.Problem("resource_denied", error.message, 403) from error
        raise W.Problem("invalid_schedule_target", "工作目录必须是有效的本机绝对目录路径") from error
    try:
        canonical = resolved.resolve(strict=True)
        if canonical != resolved or not canonical.is_dir():
            raise OSError("not a directory")
    except (OSError, RuntimeError, ValueError) as error:
        if strict_missing:
            raise W.Problem("schedule_checkout_moved", "计划绑定的目录已移动或不可用", 409) from error
        raise W.Problem("invalid_schedule_target", "指定的工作目录不存在或不是有效文件夹") from error
    if hit := (baseline.hit("read", canonical) or baseline.hit("write", canonical)):
        raise W.Problem("resource_denied", f"工作目录触及安全底线（{hit.get('why', '受保护路径')}），禁止绑定", 403)
    return str(canonical)


def _is_primary_code_resource(project, resource):
    if not isinstance(project, dict) or not isinstance(resource, dict):
        return False
    rid = resource.get("worktreeOf") or resource.get("id")
    return bool(
        rid and rid == project.get("folderResourceId")
        and resource.get("kind") == "code"
        and resource.get("permission") == "read"
    )


def _origin_allows(project, origin, key, mode=None):
    if origin is None:
        return True
    if _is_primary_code_resource(project, origin):
        return True
    if mode == "full" and origin.get("kind") == "code" and origin.get("permission") == "read":
        return True
    return bool(origin.get(key))


# 将来自计划表单或已确认计划的登记 ID 解析成检出目录。普通会话的目录在会话物化时单独建立。
def _target(selection):
    project_id = selection.get("projectId")
    raw_wd = selection.get("workingDirectory")
    if project_id is None:
        if selection.get("resourceId") is not None or selection.get("checkoutConversationId") is not None:
            raise W.Problem("invalid_schedule_target", "普通会话使用独立工作目录")
        if raw_wd is None or (isinstance(raw_wd, str) and not raw_wd.strip()):
            return dict(projectId=None), None, None
        wd_path = validate_working_directory(raw_wd, strict_missing="identity" in selection)
        wd_identity = _directory_identity(wd_path)
        return dict(projectId=None, workingDirectory=wd_path, path=wd_path, identity=wd_identity), None, None
    if raw_wd is not None and not (isinstance(raw_wd, str) and not raw_wd.strip()):
        raise W.Problem("invalid_schedule_target", "项目定时计划请通过项目目录选择，不能同时指定独立工作目录")
    if not isinstance(project_id, str):
        raise W.Problem("invalid_schedule_target", "请选择已登记项目")
    registry = W.registry()
    project = registry.get("projects", {}).get(project_id)
    if not project or project.get("kind") == "subtask":
        raise W.Problem("schedule_project_unavailable", "计划绑定的项目不存在或已失效", 409)
    resource_id = selection.get("resourceId", project.get("folderResourceId"))
    owner = selection.get("checkoutConversationId")
    if not isinstance(resource_id, str) or owner is not None and not isinstance(owner, str):
        raise W.Problem("invalid_schedule_target", "请选择项目内已授权的代码目录")
    origin = project.get("resources", {}).get(resource_id)
    if not origin or origin["kind"] != "code" or origin["permission"] != "read":
        raise W.Problem("schedule_access_revoked", "计划绑定的代码目录已失去读取授权", 403)
    origin_path = origin["path"]
    origin_identity = _directory_identity(origin_path)
    selected = dict(projectId=project_id, resourceId=resource_id, checkoutConversationId=owner,
                    originPath=origin_path, originIdentity=origin_identity, path=origin_path,
                    identity=origin_identity, checkoutResourceId=resource_id)
    # 从指定会话复制工作树绑定前，复核项目归属、授权、Git 共同目录和当前分支。`conversation_worktrees.py` 提供 Git 查询。
    if owner is not None:
        binding = _owned_checkout(registry, selected, selection.get("checkoutResourceId"))
        path = binding["path"]
        try:
            workspace = W.workspace(binding["workspaceId"])
            if workspace["path"] != path or common_dir(workspace) != common_dir(dict(path=origin_path)):
                raise ValueError("checkout identity")
            branch = git_text(workspace, "symbolic-ref", "--short", "HEAD")
        except (W.Problem, OSError, ValueError) as error:
            raise W.Problem("schedule_checkout_changed", "原工作树登记、仓库或分支已失效", 409) from error
        selected.update(path=path, identity=_directory_identity(path), workspaceId=workspace["id"],
                        branch=branch, checkoutResourceId=binding["id"])
    return selected, origin, project


# 输入来自 `scheduled_tasks.py` 的保存入口，使用 `permissions.py` 的当前版本验证模式及写入、执行上限。
def confirm_plan(target, authority, confirmed, *, max_mode=None, allow_independent=False):
    if confirmed is not True:
        raise W.Problem("confirmation", "请核对计划说明、检出目录和权限上限后确认", 403)
    if not isinstance(target, dict) or set(target) - {"projectId", "resourceId", "checkoutConversationId", "workingDirectory"}:
        raise W.Problem("invalid_schedule_target", "使用项目、工作树或本机工作目录选择执行目录")
    if not isinstance(authority, dict) or set(authority) - {"mode", "expectedRevision", "write", "execute", "independent"}:
        raise W.Problem("invalid_schedule_authority", "计划需要明确的权限上限")
    independent_flag = authority.get("independent", False)
    if type(independent_flag) is not bool:
        raise W.Problem("invalid_schedule_authority", "独立权限上限标记必须是布尔值")
    profile = permissions.default_profile()
    if type(authority.get("expectedRevision")) is not int or authority["expectedRevision"] != profile["revision"]:
        raise W.Problem("permission_changed", "当前权限已变化，请重新核对计划", 409)
    mode = authority.get("mode")
    if not isinstance(mode, str) or mode not in permissions.MODES:
        raise W.Problem("invalid_schedule_authority", "请选择有效的权限模式")
    ceiling_mode = max_mode if isinstance(max_mode, str) and max_mode in permissions.MODES else profile["mode"]
    effective_independent = bool(allow_independent or independent_flag)
    if not effective_independent and permissions.RANK[mode] > permissions.RANK[ceiling_mode]:
        raise W.Problem("schedule_authority_exceeded", "计划上限不能超过当前权限模式", 403)
    selected, origin, project = _target(target)
    ceiling = dict(mode=mode, revision=profile["revision"])
    for key in ("write", "execute"):
        wanted = authority.get(key, False)
        if type(wanted) is not bool:
            raise W.Problem("invalid_schedule_authority", "写入和执行上限必须是布尔值")
        if wanted and origin is not None and not _origin_allows(project, origin, key, mode):
            raise W.Problem("schedule_authority_exceeded", "目标目录尚无相应的写入或执行授权", 403)
        ceiling[key] = wanted
    is_independent = bool(independent_flag or permissions.RANK[mode] > permissions.RANK[profile["mode"]])
    ceiling["sandboxMode"] = permissions._scheduled_sandbox(
        mode, ceiling["write"], ceiling["execute"],
        independent=is_independent, global_sandbox=profile["sandboxMode"],
    )
    if is_independent:
        ceiling["independent"] = True
    return selected, ceiling


def confirm_model(model_profile_id):
    """Validate optional per-plan model profile ID against `models.json` or external CLI engine (`cli:<engine>[:<model>]`)."""
    if model_profile_id is None or model_profile_id == "":
        return None, None
    if not isinstance(model_profile_id, str) or not model_profile_id.strip() or len(model_profile_id.strip()) > 120:
        raise W.Problem("invalid_schedule_model", "模型档案编号无效")
    pid = model_profile_id.strip()
    if pid.startswith("cli:"):
        from . import cli_engines as CE
        parts = pid.split(":", 2)
        engine_id = parts[1].strip().lower() if len(parts) > 1 else ""
        model_override = parts[2].strip() if len(parts) > 2 else ""
        if not engine_id:
            raise W.Problem("invalid_schedule_model", "外部 CLI 引擎标识无效")
        info = CE.probe_engine(engine_id)
        if not info.get("installed"):
            raise W.Problem("schedule_model_unavailable", f"计划指定的外部 CLI 引擎 {engine_id} 当前未安装或路径不可用", 409)
        summary = dict(
            profileId=pid,
            name=info.get("name") or engine_id,
            model=model_override or info.get("defaultModel") or engine_id,
            providerName="外部官方 CLI",
            engineBinding=dict(kind="cli", engine=engine_id, model=model_override or info.get("defaultModel") or "", effort=info.get("defaultEffort") or ""),
        )
        return pid, summary
    from . import models as M
    from .model_catalog import model_source

    data = M.load()
    if data.get("error"):
        raise W.Problem("schedule_model_unavailable", "模型配置暂不可读取，请刷新后重选", 409)
    prof = next((x for x in data.get("profiles", []) if x.get("id") == pid), None)
    if not prof or not prof.get("base_url") or not prof.get("api_key") or not prof.get("model"):
        raise W.Problem("schedule_model_unavailable", "计划指定的模型档案已删除或配置不完整，请重新编辑计划选择模型", 409)
    summary = dict(
        profileId=pid,
        name=M.public_name(prof.get("name") or prof.get("model") or pid, prof.get("base_url")),
        model=prof.get("model") or "",
        providerName=(model_source(prof.get("base_url") or "") or {}).get("name", ""),
    )
    return pid, summary


# `projects.py` 查询本轮资源时，要求项目、资源、路径和目录实体同时匹配，再将当前授权与已存上限取交集。
def scoped_resource(run, project_id, resource):
    limit = run["resource"]
    if (project_id != limit["projectId"] or resource["id"] != limit["id"]
            or resource["path"] != limit["path"]):
        return None
    try:
        if _directory_identity(resource["path"]) != limit["identity"]:
            return None
    except W.Problem:
        return None
    flags = run["authority"]
    if project_id is None:
        can_write = bool(resource.get("write") and flags.get("write"))
        can_execute = bool(resource.get("execute") and flags.get("execute"))
    else:
        proj = W.registry().get("projects", {}).get(project_id)
        eff_mode = flags.get("mode")
        can_write = bool(_origin_allows(proj, resource, "write", eff_mode) and flags.get("write"))
        can_execute = bool(_origin_allows(proj, resource, "execute", eff_mode) and flags.get("execute"))
    return dict(resource, write=can_write, execute=can_execute)


# 根据计划 ID 预留一条稳定的会话身份。普通会话同时用 `work_folders.py` 确定将来建立的工作目录。
def reserve(plan, request_id=None):
    """Record the identities before either physical directory is created."""
    assert "conversationId" not in plan or plan["conversationId"] is None
    folder = None
    if plan["target"]["projectId"] is None:
        if plan["target"].get("workingDirectory"):
            folder = plan["target"]["workingDirectory"]
        else:
            from .work_folders import settings

            folder = str(Path(settings()["conversations"]) / ("定时任务-" + plan["id"]))
    return dict(plan, conversationId="app-schedule-" + plan["id"],
                _binding=dict(folder=folder, requestId=request_id))


def _own_work_resource(plan, folder):
    target = plan["target"]
    if target.get("workingDirectory"):
        wd_path = validate_working_directory(folder, strict_missing=True)
        if _directory_identity(wd_path) != target.get("identity"):
            raise W.Problem("schedule_checkout_moved", "定时会话的工作目录已移动", 409)
        path = Path(wd_path)
    else:
        path = Path(folder)
        if path.resolve() != path:
            raise W.Problem("schedule_checkout_moved", "定时会话的工作目录已移动", 409)
        path.mkdir(parents=True, exist_ok=True)
    return dict(id=plan["id"], name=path.name or str(path), path=str(path), kind="code",
                permission="read", permissionAt=time.time(), permissionSource="user",
                write=True, execute=True)


# 返回会话登记所需字段。项目资源 ID 用于声明范围，`scheduledRun.resource` 另外固定实际检出的 ID、路径和目录身份。
def _scope_fields(plan, target, authority, resource, run_id=None, *, model_profile_id=None):
    project_id = target["projectId"]
    if project_id:
        actual = dict(id=target["checkoutResourceId"], projectId=project_id, path=target["path"],
                      identity=target["identity"])
        resource_ids = [target["resourceId"]]
    else:
        actual = dict(id=resource["id"], projectId=None, path=resource["path"],
                      identity=_directory_identity(resource["path"]))
        resource_ids = [resource["id"]]
    sched_run = dict(id=run_id, planId=plan["id"], authority=authority, resource=actual)
    if model_profile_id:
        sched_run["modelProfileId"] = model_profile_id
    return dict(resourceIds=resource_ids, scheduledRun=sched_run)


# 复制仍生效且路径吻合的工作树登记，供定时会话解析选定资源。
def _with_checkout(data, fields, target):
    checkouts = {}
    if target.get("checkoutConversationId"):
        checkout = _owned_checkout(data, target, target["checkoutResourceId"])
        if checkout["path"] != target["path"] or checkout["workspaceId"] != target["workspaceId"]:
            raise W.Problem("schedule_checkout_changed", "计划工作树的登记目录已变化", 409)
        # 只在定时任务的专属会话里选中这棵树，不切换原会话的工作区。
        checkouts[target["resourceId"]] = dict(checkout, active=True)
    return dict(fields, codeWorktrees=checkouts)


# `scheduled_tasks.py` 在保存或恢复计划时调用。核对已有会话的归属，或由 `workbench.py` 创建预留 ID 对应的会话。
def materialize(plan, sv):
    ident = plan["conversationId"]
    target = plan["target"]
    data = W.registry()
    thread = data["threads"].get(ident)
    if thread:
        if (thread.get("scheduledPlanId") != plan["id"] or thread.get("projectId") != target["projectId"]
                or not sv._resolve_sid(ident)):
            raise W.Problem("schedule_conversation_unavailable", "原定时会话身份无法核对", 409)
        return
    folder = plan["_binding"]["folder"]
    directory = W.home() / "conversations" / ("scheduled-" + plan["id"])
    own = None
    try:
        if folder:
            own = _own_work_resource(plan, folder)
        if directory.resolve() != directory:
            raise W.Problem("schedule_conversation_unavailable", "原定时会话目录已移动", 409)
        directory.mkdir(parents=True, exist_ok=True)
        w = W.register(str(directory), kind="conversation")
        fields = dict(id=ident, projectless=True, projectId=target["projectId"], scheduledPlanId=plan["id"],
                      **_scope_fields(plan, target, plan["authority"], own, model_profile_id=plan.get("modelProfileId")))
        if own:
            fields["workResource"] = own
        code, result = W._create_thread(w, plan["title"], "discussion", sv,
                                        binding=_with_checkout(data, fields, target))
        if code != 200:
            raise W.Problem(result.get("code", "schedule_conversation_failed"),
                            result.get("error", "无法建立定时会话"), code)
    except (OSError, RuntimeError, ValueError) as error:
        raise W.Problem("schedule_conversation_failed", "无法建立定时会话，请核对工作目录", 409) from error


def rebind_thread(plan, sv):
    """Refresh an idle scheduled thread's target, workResource, authority, and model binding."""
    ident = plan.get("conversationId")
    if not ident or not sv._resolve_sid(ident):
        return False
    data = W.registry()
    thread = data["threads"].get(ident)
    if not thread or thread.get("scheduledPlanId") != plan["id"] or thread.get("archived"):
        return False
    target = plan["target"]
    own = None
    if target["projectId"] is None:
        if target.get("workingDirectory"):
            folder = target["workingDirectory"]
        else:
            from .work_folders import settings

            folder = str(Path(settings()["conversations"]) / ("定时任务-" + plan["id"]))
        own = _own_work_resource(plan, folder)
    prev_run = thread.get("scheduledRun") or {}
    prev_res = prev_run.get("resource") or {}
    target_path = own["path"] if own else target.get("path")
    same_target = (prev_res.get("projectId") == target["projectId"] and prev_res.get("path") == target_path)
    fields = _scope_fields(
        plan, target, plan["authority"], own,
        prev_run.get("id") if same_target else None,
        model_profile_id=plan.get("modelProfileId"),
    )

    def sync(reg):
        live_thread = reg["threads"].get(ident)
        if not live_thread or live_thread.get("scheduledPlanId") != plan["id"]:
            return False
        live_thread["projectId"] = target["projectId"]
        if own is not None:
            live_thread["workResource"] = own
        else:
            live_thread.pop("workResource", None)
        live_thread.update(_with_checkout(reg, fields, target))
        return True

    return bool(W.change_registry(sync))


# `record` 是本次运行的冻结计划。重新核对目录及会话，按实时权限收紧已批准上限，最后返回发送参数与实际执行范围。
def prepare(record, ident, sv):
    """Recheck the plan before attaching the scope of this particular run."""
    plan = record["plan"]
    signed = plan["target"]
    current, origin, project = _target(signed)
    if signed != current:
        raise W.Problem("schedule_checkout_changed", "当前检出目录身份与计划确认时不同", 409)
    saved = plan["authority"]
    profile = permissions.default_profile()
    is_independent = saved.get("independent") is True
    if is_independent and saved.get("mode") in permissions.MODES:
        eff_mode = saved["mode"]
    else:
        eff_mode = permissions._min_mode(saved["mode"], profile["mode"])
    authority = dict(saved, mode=eff_mode)
    if origin is not None:
        for key in ("write", "execute"):
            authority[key] = bool(saved[key] and _origin_allows(project, origin, key, eff_mode))
    authority["sandboxMode"] = permissions._scheduled_sandbox(
        eff_mode, bool(authority.get("write")), bool(authority.get("execute")),
        independent=is_independent, global_sandbox=profile["sandboxMode"],
    )
    model_pid, model_summary = confirm_model(plan.get("modelProfileId"))
    project_id = current["projectId"]
    thread = W.registry()["threads"].get(ident, {})
    directory = sv._resolve_sid(ident)
    if (thread.get("scheduledPlanId") != plan["id"] or thread.get("projectId") != project_id
            or thread.get("archived") or not directory):
        raise W.Problem("schedule_conversation_unavailable", "请恢复计划绑定的定时会话", 409)
    active_process = getattr(sv, "_active_proc", None)
    if active_process and active_process(directory) is not None:
        raise W.Problem("active_run", "定时会话仍有运行正在执行", 409)
    own = thread.get("workResource")
    if project_id is None and (not own or own.get("permission") != "read"
                               or (current.get("workingDirectory") and own.get("path") != current["path"])
                               or not scoped_resource(thread["scheduledRun"], None, own)):
        raise W.Problem("schedule_access_revoked", "定时会话工作目录已变化或撤权", 403)
    fields = _scope_fields(plan, current, authority, own, record["id"], model_profile_id=model_pid)
    actual = fields["scheduledRun"]["resource"]

    # 通过 `workbench.py` 的登记更新绑定本轮运行。发送前再以 `projects.py` 读出的实际范围校验读取权限。
    def attach(data):
        thread = data["threads"][ident]
        thread.update(_with_checkout(data, fields, current))

    W.change_registry(attach)
    scope = projects.scope(ident)
    if not any(resource["id"] == actual["id"] and resource["permission"] == "read" for resource in scope["resources"]):
        raise W.Problem("schedule_access_revoked", "会话执行范围无法核对，未发送", 403)
    route = f"/api/v2/conversations/threads/{ident}/send"
    text = plan["instructions"]
    event_block = record.get("eventBlock")
    if isinstance(event_block, str) and event_block.strip():
        text = f"{event_block.strip()}\n\n{text}"
    body = dict(text=text, crew="l0", expectedScopeRevision=scope["revision"])
    execution = dict(authority=authority, projectId=project_id, path=actual["path"], resourceId=actual["id"],
                     checkoutConversationId=current.get("checkoutConversationId"),
                     **({"model": model_summary} if model_summary else {}))
    return ident, route, body, execution
