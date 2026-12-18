"""项目会话的工作位置。切换只换绑定，不把一个任务的文件合入另一个任务。"""
import os
import shutil
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

from . import conversation_worktrees as trees, projects, workbench as W
from .filelock import FileLock
from .windows_paths import io_path, resolve_path


def checkout_root():
    from . import session_folders

    return session_folders.sessions_root()


def legacy_checkout_root():
    from . import session_folders

    return session_folders.legacy_checkout_root()


def source_lock(path, *, timeout=10):
    key = W.digest(os.path.normcase(str(path)).encode())[:20]
    return FileLock(W.home() / (key + ".git.lock"), timeout=timeout)


def _bindings(thread, resource):
    origin = resource["id"]
    for key, binding in projects.checkout_bindings(thread):
        if (key == origin and binding["projectId"] == thread["projectId"]
                and binding["sourcePath"] == resource["path"]):
            yield binding


def _bind(thread, origin, binding, mode, *, primary=True):
    """只向当前执行范围暴露选中的树。停放的树保留独立的检出及历史资源 ID。"""
    current = thread.setdefault("codeWorktrees", {})
    parked = thread.setdefault("parkedWorktrees", {}).setdefault(origin, {})
    old = current.pop(origin, None)
    if old:
        parked[old["id"]] = dict(old, active=False)
    if binding:
        parked.pop(binding["id"], None)
        current[origin] = dict(binding, active=True, used=True)
    thread.pop("workroomLocation", None)
    # worktreeMode 只决定主仓的位置，附加仓各自保存选择。
    if primary:
        thread["worktreeMode"] = mode
    else:
        thread.setdefault("additionalWorktreeModes", {})[origin] = mode


def _pending_path(root, name):
    # 沿用工作区的路径检查。复制、删除针对文件本身，不能把树内链接指向的另一个文件删掉。
    W.file_path_from_root(root, name)
    return io_path(root / name, tree=True)


def _copy_pending(source, target, start, *, relative_path=None):
    """Git 只列路径。直接复制磁盘字节，避免 git apply 改写换行而使首次编辑的文件版本失效。"""
    src_root, dest_root = resolve_path(source["path"]), resolve_path(target["path"])
    changes = W.safe_git(source, ["diff", "--name-status", "-z", "--no-ext-diff", "--no-textconv",
                                   "--no-renames", "--ignore-submodules=all", start, "--"]).stdout
    fields = changes.decode("utf8").split("\0")
    files = []
    # 先删除新树中已移除的文件，处理文件和目录互换。只移除空目录，不对目录做递归删除。
    for status, name in zip(fields[::2], fields[1::2]):
        if status in ("D", "T"):
            old = _pending_path(dest_root, name)
            if old.is_file() or old.is_symlink():
                old.unlink()
                parent = old.parent
                while parent != io_path(dest_root, tree=True) and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
        if status != "D":
            files.append(name)
    names = W.safe_git(source, ["ls-files", "-z", "--others", "--exclude-standard"]).stdout
    files.extend(name for name in names.decode("utf8").split("\0") if name and not name.endswith("/"))
    # autocrlf 可以让 Git 认为文件干净，但新检出的换行与用户刚读到的不同。
    # 仅补上本次待编辑的已检出文件，写入时仍按原 expected_revision 核对。
    if relative_path and relative_path not in files and _pending_path(dest_root, relative_path).is_file():
        files.append(relative_path)
    for name in files:
        try:
            src = _pending_path(src_root, name)
            dest = _pending_path(dest_root, name)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_symlink():
                dest.unlink()
            shutil.copy2(src, dest, follow_symlinks=False)
        except OSError as error:
            raise W.Problem("checkout_copy_failed", f"无法复制 {name}，请检查文件是否仍在或被占用。", 409) from error


def _undo_creation(local, destination, branch, *, stop_at=None):
    """只清理本次未创建成功的检出，包括复制过来的未提交内容。"""
    from . import session_folders

    with source_lock(local["path"]):
        W.safe_git(local, ["worktree", "remove", "--force", "--", str(destination)])
        W.safe_git(local, ["branch", "-D", branch])
    session_folders.prune_empty_worktree_ancestors(destination, stop_at=stop_at)


def _create(resource, project_id, name, automatic, *, start=None, pending=None, thread_id=None, session_dir=None):
    from . import session_folders

    local = W.register(resource["path"])
    base = W.git_head(local)
    if not base.get("head") or W.local_writer_root(local["path"]) != Path(local["path"]):
        raise W.Problem("repository_root_required", "独立工作树需要有提交的 Git 项目根目录", 409)
    start = start or base["head"]
    root_base = checkout_root()
    destination, branch, allocated_dir = session_folders.allocate_worktree_path(
        thread_id, project_id, base=root_base, session_dir=session_dir
    )
    W.safe_git(local, ["worktree", "add", "-b", branch, str(destination), start])
    if pending is not None:
        pending.callback(_undo_creation, local, destination, branch, stop_at=root_base)
    workspace = W.register(str(destination), "worktree", local["id"])
    if pending is not None:
        pending.callback(W.change_registry, lambda data: data["workspaces"].pop(workspace["id"], None))
    return dict(id=W.digest(str(destination).encode())[:32], path=workspace["path"], name=name,
                workspaceId=workspace["id"], sourcePath=resource["path"], projectId=project_id,
                branch=branch, baseBranch=base["branch"], baseCommit=base["head"], startCommit=start,
                automatic=automatic, active=True, used=True, _sessionDir=str(allocated_dir))


def _from_current(resource, selected, project_id, name, automatic, pending, *, relative_path=None, thread_id=None, session_dir=None):
    """从已选检出的 HEAD 开始，在同一次写入锁内复制它的未提交文件。"""
    with FileLock(W.writer_lock_path(selected["path"])):
        head = W.git_head(selected).get("head")
        if not head:
            return None
        binding = _create(resource, project_id, name, automatic, start=head, pending=pending,
                          thread_id=thread_id, session_dir=session_dir)
        _copy_pending(selected, binding, head, relative_path=relative_path)
        return binding


def fork_checkouts(parent, pending):
    """按父会话实际选中的代码目录分叉。每次仅锁正在复制的检出，不读取草稿视图。"""
    roots = {}
    child_session_dir = None
    for selected in projects._scope(parent)["resources"]:
        if selected["kind"] != "code" or selected["permission"] != "read":
            continue
        origin = selected.get("worktreeOf") or selected["id"]
        # 没有提交的目录仍可按原授权读取，但不能建立独立 Git 工作树。
        roots[origin] = None
        if not (Path(selected["path"]) / ".git").exists():
            continue
        resource = projects.retained_code(parent["id"], origin)
        with source_lock(resource["path"]):
            created = _from_current(resource, selected, parent["projectId"], "分支工作树", True, pending,
                                    session_dir=child_session_dir)
            if created is not None and child_session_dir is None:
                child_session_dir = created.get("_sessionDir")
            roots[origin] = created
    return roots


def choices(thread, resource):
    origin = resource["id"]
    current = origin
    rows = [dict(id=origin, name="项目原目录", path=resource["path"],
                 branch=W.git_head(resource).get("branch", ""), automatic=False)]
    for item in _bindings(thread, resource):
        if item.get("active"):
            current = item["id"]
        rows.append(dict(id=item["id"], name=item.get("name") or "独立工作树", path=item["path"],
                         branch=item.get("branch") or W.git_head(item).get("branch", ""),
                         automatic=bool(item.get("automatic"))))
    if origin == projects.project(thread["projectId"]).get("folderResourceId"):
        mode = thread.get("worktreeMode", "local")
    else:
        mode = thread.get("additionalWorktreeModes", {}).get(origin, "manual" if current != origin else "local")
    return dict(current=current, mode=mode, items=rows)


def _switch_during_run(thread, resource, target, mode):
    """运行中只替换当前根的检出地址。其他授权、插件、附件仍使用开工时的快照。"""
    origin, ident = resource["id"], thread["id"]
    before = projects._scope(thread)
    previous = next(r for r in before["resources"] if (r.get("worktreeOf") or r["id"]) == origin)
    snapshot = before["lastRun"]
    captured = next(r for r in snapshot["resources"] if r["id"] == previous["id"])
    new = target or resource
    captured.update(id=new["id"], path=new["path"], name=new["name"])
    primary = origin == before.get("folderResourceId")
    if primary and (snapshot.get("checkoutAccess") or {}).get("resourceId") == previous["id"]:
        snapshot["checkoutAccess"]["resourceId"] = new["id"]
    # 本轮问题中的清单始终以发问时的编号为准。多次切换只投影起点到当前检出，
    # 不把切走的工作树当成新树的工具参数别名。
    projection = snapshot.setdefault("checkoutProjection", {})
    initial = next((key for key, value in projection.items() if value == previous["id"]), previous["id"])
    if initial == new["id"]:
        projection.pop(initial, None)
    else:
        projection[initial] = new["id"]
    # 模型本轮拿过的原目录编号只指向该仓首次自动分配的树。切树时不影响其他仓。
    if mode == "auto" and target and previous["id"] == origin:
        snapshot.setdefault("checkoutAllocations", {})[origin] = new["id"]
    else:
        snapshot.get("checkoutAllocations", {}).pop(origin, None)
    W.change_registry(lambda data: _bind(data["threads"][ident], origin, target, mode, primary=primary))
    W.atomic_json(projects._snapshot_path(ident), dict(conversationId=ident, snapshot=snapshot))


def busy_write_hint(thread, resource, source):
    """写入前遇到占用时，只提示本次工具实际能切换的项目根。"""
    if (not W.parallel_project_chat(thread) or not source.get("nativeExecutor")
            or source.get("role") != "executor"
            or not (Path(resource["path"]) / ".git").exists() or not W.git_head(resource).get("head")):
        return ""
    target = resource.get("worktreeOf") or resource["id"]
    return ('本次未写入。任务能独立完成时可直接调用 use_tool_group(group="workspace")，'
            f'再用 manage_worktrees(action="list", resource_id="{target}") 查看可复用的树，'
            '或对同一 resource_id 用 action="create" 和 name '
            '从原目录已提交版本新建并切换。需保留当前检出的未提交内容时传 source="current"。切换后按 current 重新核对文件。')


def ensure_for_action(thread, resource, *, relative_path=None):
    """纯问答和读取不建树。第一项开发动作创建后，后续任务沿用选中的树。"""
    origin = resource["id"]
    access = (thread.get("resourceSnapshot") or {}).get("checkoutAccess") or {}
    mode = (thread.get("worktreeMode") if origin == access.get("resourceId")
            else thread.get("additionalWorktreeModes", {}).get(origin))
    if (mode != "auto" or resource.get("worktreeOf")
            or not thread.get("projectId") or thread.get("subtaskOf") or thread.get("scheduledRun")
            or not (Path(resource["path"]) / ".git").exists()):
        return origin
    with ExitStack() as pending, source_lock(resource["path"]):
        current = projects.conversation(thread["id"])
        active = current.get("codeWorktrees", {}).get(origin)
        if active and active.get("active"):
            return active["id"]
        target = _from_current(resource, resource, current["projectId"], "自动工作树", True, pending,
                               relative_path=relative_path, thread_id=current["id"])
        if not target:
            return origin
        target_session_dir = target.pop("_sessionDir", None)
        pending.pop_all()
        if target_session_dir and not current.get("sessionDir"):
            W.change_registry(lambda data: data["threads"][current["id"]].setdefault("sessionDir", target_session_dir))
        _switch_during_run(current, resource, target, "auto")
        from . import session_folders
        session_folders.refresh_indexes(base=checkout_root(), project_id=current.get("projectId"))
        return target["id"]


def switch(thread, resource, body, sv, *, during_run=False):
    ident, origin = thread["id"], resource["id"]
    with ExitStack() as pending, source_lock(resource["path"]):
        thread, resource = trees.selected(ident, origin)
        if not during_run:
            trees.idle(thread, sv)
        action = body["operation"]
        mode = "manual"
        if action == "create":
            name = body.get("name")
            if not isinstance(name, str) or not name.strip():
                raise W.Problem("invalid_name", "请填写工作树名称")
            source = body.get("source", "committed")
            if source == "current":
                selected = trees.current_workspace(thread, resource)
                target = _from_current(resource, selected, thread["projectId"], name.strip(), False, pending,
                                       thread_id=ident)
                if not target:
                    raise W.Problem("repository_root_required", "独立工作树需要有提交的 Git 项目根目录", 409)
                pending.pop_all()
            elif source == "committed":
                target = _create(resource, thread["projectId"], name.strip(), False, thread_id=ident)
            else:
                raise W.Problem("invalid_source", "请选择从当前内容或从已提交版本创建")
            target_session_dir = target.pop("_sessionDir", None)
            if target_session_dir and not thread.get("sessionDir"):
                W.change_registry(lambda data: data["threads"][ident].setdefault("sessionDir", target_session_dir))
        elif action == "auto":
            mode = "auto"
            target = next((b for b in _bindings(thread, resource) if b.get("automatic")), None)
        elif body.get("checkoutId") == origin:
            mode, target = "local", None
        else:
            target = next((b for b in _bindings(thread, resource) if b["id"] == body.get("checkoutId")), None)
            if not target:
                raise W.Problem("not_found", "此会话没有该工作树", 404)
            if target.get("automatic"):
                mode = "auto"
        if target and action != "create":
            workspace = W.workspace(target["workspaceId"])
            if (str(Path(target["path"]).resolve()) != workspace["path"]
                    or trees.common_dir(workspace) != trees.common_dir(resource)):
                raise W.Problem("workspace_changed", "工作树路径或所属仓库已变化", 409)
        if during_run:
            _switch_during_run(thread, resource, target, mode)
        else:
            def bind(data):
                primary = data["projects"][thread["projectId"]].get("folderResourceId") == origin
                _bind(data["threads"][ident], origin, target, mode, primary=primary)

            W.change_registry(bind)
        if action == "create":
            from . import session_folders
            session_folders.refresh_indexes(base=checkout_root(), project_id=thread.get("projectId"))
        return choices(projects.conversation(ident), resource)


def manage(root, action, name=None, checkout_id=None, resource_id=None, source="committed"):
    """模型选择同一项目、同一会话拥有的检出，不接收任意磁盘路径。"""
    from . import code_service
    from .tools import current_call

    owner = current_call() or {}
    thread = projects.conversation(owner["sessionId"])
    scope = projects._scope(thread)
    if (not thread.get("projectId") or not owner.get("nativeExecutor")
            or owner.get("role") != "executor" or thread.get("scheduledRun")):
        raise W.Problem("no_checkout", "当前会话未绑定可切换的项目根目录", 409)
    primary = scope.get("folderResourceId")
    captured = {r["id"]: r["path"] for r in (scope["lastRun"] or {}).get("resources", [])}
    repos = {r.get("worktreeOf") or r["id"]: r for r in scope["resources"]
             if r["kind"] == "code" and r["permission"] == "read" and captured.get(r["id"]) == r["path"]}
    target = primary if resource_id is None else resource_id
    origin = next((rid for rid, item in repos.items() if target in (rid, item["id"])), None)
    if origin is None and action == "list" and resource_id is None and repos:
        origin = next(iter(repos))
    if origin is None:
        raise W.Problem("no_checkout", "请用 list 返回的 resourceId 指定本轮已选的代码仓库", 409)
    code_service.context_resource(root, repos[origin]["id"], None if action == "list" else "write")
    thread, resource = trees.selected(thread["id"], origin)
    if action == "list":
        result = choices(thread, resource)
        sources = projects.project(thread["projectId"])["resources"]
        result["repositories"] = [
            dict(resourceId=rid, current=item["id"], name=sources[rid]["name"], primary=rid == primary)
            for rid, item in repos.items()
        ]
    elif action in ("create", "select", "auto"):
        result = switch(thread, resource, dict(operation=action, name=name, checkoutId=checkout_id, source=source),
                        None, during_run=True)
    else:
        raise W.Problem("invalid_operation", "请选择查看、新建或切换工作树")
    return dict(ok=True, resourceId=origin, **result)
