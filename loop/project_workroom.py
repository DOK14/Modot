"""Human workroom binding: reuse project roots and the existing file service.

Resolution is metadata-only. Opening registers the same directory; it does not
copy source, initialize Git, grant Agent capabilities or choose an executor.
"""
# 主要引用方包括 `workbench.py`。
# 本模块把会话或项目中的可读代码资源解析成工作间入口，
# 并为代码链接和桌面打开操作核对同一份检出目录。
import hashlib
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from .filelock import FileLock
from . import baseline, permissions, projects, workbench as W


# 路由按用户入口传入一个 ID。会话入口使用当前选中的资料范围；项目入口列出项目资源。
# roots 的 resourceId 指向实际选择项，originResourceId 保留它在项目登记中的来源。
def context(conversation_id=None, project_id=None):
    if any(value is not None and (not isinstance(value, str) or not value) for value in (conversation_id, project_id)):
        raise W.Problem('workroom_scope', '项目和会话身份须为非空字符串')
    if conversation_id and project_id:
        raise W.Problem('workroom_scope', '请只选择当前会话或一个项目')
    thread = projects.conversation(conversation_id) if conversation_id else None
    if thread:
        scope = projects.scope(thread['id'])
        project_id = scope['projectId']
        resources = scope['resources']
        revision = scope['revision']
    else:
        owner = projects.project(project_id) if project_id else None
        resources = list((owner or {}).get('resources', {}).values())
        revision = W.digest(json.dumps(resources, sort_keys=True).encode())
    owner = projects.project(project_id) if project_id else None
    roots = []
    for resource in resources:
        if resource.get('kind') != 'code' or resource.get('permission') != 'read':
            continue
        origin = resource.get('worktreeOf') or resource['id']
        source = (owner or {}).get('resources', {}).get(origin, resource)
        roots.append(dict(resourceId=resource['id'], originResourceId=origin,
                          name=source['name'], path=resource['path'],
                          checkout='worktree' if resource.get('worktreeOf') else 'local'))
    location = (thread or {}).get("workroomLocation") or {}
    preferred = next((r for r in roots if r["resourceId"] == location.get("resourceId")
                      and location.get("projectId") == project_id), None)
    initial = None
    if preferred:
        try:
            relative = location["directory"]
            target = W.file_path({"path": preferred["path"]}, relative or ".")
            if target.is_dir() and target == Path(preferred["path"]) / relative:
                initial = dict(resourceId=preferred["resourceId"], directory=relative)
        except (W.Problem, OSError, KeyError, ValueError):
            pass
    readonly = bool(thread and (thread.get('readonlyEvidence') or thread.get('subtaskOf')))
    status = 'readonly' if readonly else 'ready' if roots else 'no_code' if owner else 'no_project'
    return dict(project=dict(id=owner['id'], name=owner['name']) if owner else None,
                conversationId=conversation_id or None, scopeRevision=revision,
                roots=roots, status=status, **({'importLocation': initial} if initial else {}),
                notice='历史或委托审查请继续使用原审查入口。' if readonly else
                '' if roots else '未选择项目。' if not owner else
                '此范围没有可读的代码目录。' if not roots else '')


# body 来自工作间的目录选择请求。resourceId 和 scopeRevision 由上一次 context 返回；
# 用它们核对选择，再登记实际路径，返回供文件及 Git 接口使用的 workspaceId。
def open_root(body):
    if set(body) - {'conversationId', 'projectId', 'resourceId', 'scopeRevision', '_request_id'}:
        raise W.Problem('workroom_arguments', '工作间选择包含未知字段')
    cid, pid = body.get('conversationId'), body.get('projectId')
    view = context(cid, pid)
    if view['status'] == 'readonly':
        raise W.Problem('readonly_evidence', view['notice'], 403)
    if not isinstance(body.get('scopeRevision'), str) or body['scopeRevision'] != view['scopeRevision']:
        raise W.Problem('workroom_changed', '项目或会话范围已变化，请刷新后选择', 409)
    root = next((r for r in view['roots'] if r['resourceId'] == body.get('resourceId')), None)
    if not root:
        raise W.Problem('resource_denied', '此代码目录不属于当前工作间范围', 403)
    path = Path(root['path'])
    if not path.is_absolute() or not path.is_dir() or path.resolve() != path:
        raise W.Problem('resource_moved', '代码目录不存在或路径已变化，未打开其他目录', 409)
    # Only the existing registry is updated; no file content or model grant changes.
    workspace = W.register(str(path))
    if context(cid, pid)['scopeRevision'] != view['scopeRevision']:
        raise W.Problem('workroom_changed', '打开期间范围已变化，请重新选择', 409)
    return dict(workspaceId=workspace['id'], projectId=view['project']['id'] if view['project'] else None,
                resourceId=root['resourceId'], path=str(path), checkout=root['checkout'],
                scopeRevision=view['scopeRevision'])


def _local_once_allowed(conversation_id, scope_revision, resolved):
    """Bind a one-time open receipt to the exact path of the read-only tab."""
    if not re.fullmatch(r'local:[0-9a-f]{32}', scope_revision):
        return False
    with permissions.database() as db:
        found = db.execute("SELECT data FROM requests WHERE id=?", (scope_revision.removeprefix('local:'),)).fetchone()
    if not found:
        return False
    row = json.loads(found[0])
    action = row.get('action') or {}
    return (
        row.get('state') == 'consumed' and row.get('reviewer') == 'human'
        and row.get('sessionId') == conversation_id and row.get('mode') == 'ask'
        and action.get('kind') == 'open-local-file' and action.get('path') == str(resolved)
    )


def _validate_local_file_path(conversation_id, raw_path):
    """校验本机绝对文件路径本身是否合法、存在、非网络位置、未触及硬底线且所属会话允许查看。"""
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 4096 or any(ord(c) < 32 for c in raw_path):
        raise W.Problem('invalid_file_link', '文件链接须包含会话和有效路径')
    target = Path(raw_path).expanduser()
    if not target.is_absolute() or '..' in target.parts:
        raise W.Problem('file_link_unavailable', '当前检出目录没有这个可读取文件', 404)
    if os.name == 'nt':
        if (len(target.drive) != 2 or target.drive[1:] != ':'
                or any(os.path.isreserved(part) or ':' in part for part in target.parts[1:])):
            raise W.Problem('invalid_file_link', '请提供普通本机文件的绝对路径', 403)
    # 在探测文件是否存在之前先过一次硬底线检查，避免通过 404/403 差异反推敏感文件是否存在。
    if hit := baseline.hit('read', target.resolve(strict=False)):
        raise W.Problem('resource_denied', f"路径触及安全底线（{hit.get('why', '受保护路径')}），禁止打开", 403)
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        raise W.Problem('file_link_unavailable', '所给本机文件不存在或不可访问', 404) from None
    if os.name == 'nt':
        import ctypes
        from . import repository_staging
        if repository_staging._kernel().GetDriveTypeW(ctypes.c_wchar_p(resolved.anchor)) not in {2, 3, 5, 6}:
            raise W.Problem('network_path', '这是网络位置，不能作为本机文件直接打开', 403)
    if not resolved.is_file():
        raise W.Problem('file_link_unavailable', '所给本机路径不是普通文件', 404)
    if hit := baseline.hit('read', resolved):
        raise W.Problem('resource_denied', f"路径触及安全底线（{hit.get('why', '受保护路径')}），禁止打开", 403)
    thread = projects.conversation(conversation_id)
    if thread.get('readonlyEvidence') or thread.get('subtaskOf'):
        raise W.Problem('file_link_unavailable', '历史或子任务会话不能打开外部本机文件', 403)
    return resolved


def _resolve_local_file(conversation_id, raw_path, *, scope_revision='local', allow_authorize=False):
    """在完全访问、帮我批准或本会话已授权时，允许以只读方式解析本机任意非底线绝对文件路径。"""
    resolved = _validate_local_file_path(conversation_id, raw_path)
    mode = permissions.effective_mode() if allow_authorize else permissions.profile(conversation_id)['mode']
    parent = str(resolved.parent)
    scope = dict(kind='local-dir-read', target=parent, label=f"本会话允许查看目录 {resolved.parent.name or parent}")
    if scope_revision != 'local':
        if not _local_once_allowed(conversation_id, scope_revision, resolved):
            raise W.Problem('file_link_unavailable', '本次批准不适用于这个文件', 404)
    elif mode == 'ask' and not permissions.has_session_grant(conversation_id, scope):
        if allow_authorize:
            approved = permissions.authorize(
                dict(kind='open-local-file', path=str(resolved), directory=parent),
                session_scope=scope,
            )
            if approved and not permissions.has_session_grant(conversation_id, scope):
                receipt = f'local:{approved}'
                if _local_once_allowed(conversation_id, receipt, resolved):
                    scope_revision = receipt
        else:
            # 保持 404（不向被动 GET 暴露未批准文件），并用明确错误码让用户手点链接时可弹出确认。
            raise W.Problem('local_file_approval_required', '该本机文件不在当前项目目录内，确认后可只读打开', 404)
    return scope_revision, {'resourceId': 'local', 'path': parent}, str(resolved), resolved


def authorize_linked_file(body):
    """用户手动点击外部文件链接后，在「请求批准」档下签发单次只读句柄或本会话目录只读白名单。"""
    if (not isinstance(body, dict)
            or set(body) - {'conversationId', 'path', 'scope', '_request_id'}
            or not isinstance(body.get('conversationId'), str) or not body['conversationId']
            or not isinstance(body.get('path'), str) or not body['path']):
        raise W.Problem('workroom_arguments', '手动授权外部文件链接需要有效的会话与路径')
    grant_scope = body.get('scope', 'once')
    if grant_scope not in {'once', 'session'}:
        raise W.Problem('workroom_arguments', '授权范围须为 once 或 session')
    conversation_id = body['conversationId']
    resolved = _validate_local_file_path(conversation_id, body['path'])
    parent = str(resolved.parent)
    current_prof = permissions.profile(conversation_id)
    if current_prof['mode'] != 'ask':
        return linked_file(conversation_id, str(resolved), 'local', 'local')
    now = time.time()
    grant_id = uuid.uuid4().hex
    action = dict(kind='open-local-file', path=str(resolved), directory=parent)
    encoded = json.dumps(action, sort_keys=True, ensure_ascii=False, allow_nan=False)
    scope_obj = dict(kind='local-dir-read', target=parent, label=f"本会话允许查看目录 {resolved.parent.name or parent}")
    row = dict(
        id=grant_id,
        runId='manual-link-open',
        sessionId=conversation_id,
        action=action,
        sessionScope=scope_obj,
        fingerprint=hashlib.sha256(encoded.encode()).hexdigest(),
        revision=current_prof['revision'],
        mode='ask',
        createdAt=now,
        expiresAt=now + permissions.TTL,
        consumedAt=now,
        state='consumed',
        reviewer='human',
        reason='用户手动允许本会话查看该目录' if grant_scope == 'session' else '用户手动确认打开该本机文件一次',
    )
    with permissions.database() as db:
        db.execute("INSERT INTO requests VALUES(?,?,?)", (grant_id, row['runId'], json.dumps(row)))
        if grant_scope == 'session':
            norm = permissions._normalize_grant_target('local-dir-read', parent)
            if norm:
                gid = hashlib.sha256(f"{conversation_id}\0local-dir-read\0{norm}".encode('utf-8')).hexdigest()[:32]
                db.execute(
                    "INSERT OR REPLACE INTO session_grants(id, session, kind, target, created_at) VALUES(?,?,?,?,?)",
                    (gid, conversation_id, 'local-dir-read', norm, now),
                )
    receipt = 'local' if grant_scope == 'session' else f'local:{grant_id}'
    return linked_file(conversation_id, str(resolved), 'local', receipt)


def _linked_path(conversation_id, path, resource_id=None, scope_revision=None, *, allow_authorize=False):
    """Resolve the original link or revalidate an already selected checkout (or authorized local file)."""
    if not conversation_id or not isinstance(path, str) or not path or len(path) > 4096 or any(ord(c) < 32 for c in path):
        raise W.Problem('invalid_file_link', '文件链接须包含会话和有效路径')
    if resource_id == 'local' or scope_revision == 'local':
        return _resolve_local_file(
            conversation_id, path, scope_revision=scope_revision or 'local', allow_authorize=allow_authorize,
        )
    target = Path(path)
    if ('..' in target.parts or target.anchor and not target.is_absolute()
            or any(':' in piece for piece in target.parts if piece != target.anchor)):
        raise W.Problem('invalid_file_link', '文件链接须指向当前检出目录中的文件', 403)
    view = context(conversation_id)
    if scope_revision is not None and scope_revision != view['scopeRevision']:
        raise W.Problem('workroom_changed', '会话检出目录已变化，请重新打开链接', 409)
    matches = []
    if view['status'] == 'ready':
        for root in view['roots']:
            if resource_id is not None and root['resourceId'] != resource_id:
                continue
            base = Path(root['path'])
            if target.is_absolute() and not target.is_relative_to(base):
                continue
            relative = (target.relative_to(base) if target.is_absolute() else target).as_posix()
            try:
                if not base.is_absolute() or base.resolve() != base or not base.is_dir():
                    continue
                file = W.file_path_from_root(base, relative)
                if file.is_file():
                    matches.append((root, relative, file))
            except (W.Problem, OSError, RuntimeError):
                continue
    if not matches:
        # 路径不在当前绑定目录里时，如果是本机绝对路径且当前档位/授权允许，则作为本机标签页打开（受硬底线保护）。
        if resource_id is None and target.is_absolute():
            return _resolve_local_file(conversation_id, path, allow_authorize=allow_authorize)
        if view['status'] != 'ready':
            raise W.Problem('file_link_unavailable', view['notice'], 403)
        raise W.Problem('file_link_unavailable', '当前检出目录没有这个可读取文件', 404)
    if target.is_absolute():
        matches.sort(key=lambda match: len(Path(match[0]['path']).parts), reverse=True)
    elif len(matches) != 1:
        raise W.Problem('ambiguous_file_link', '多个检出目录中有同名文件，请使用完整路径', 409)
    return view['scopeRevision'], *matches[0]


def _check_link_scope(conversation_id, scope_revision, base, relative, file):
    if scope_revision == 'local' or scope_revision.startswith('local:'):
        if baseline.hit('read', file) or not file.is_file():
            raise W.Problem('file_link_unavailable', '本机文件已不可读取', 403)
        return
    if (context(conversation_id)['scopeRevision'] != scope_revision
            or W.file_path_from_root(Path(base), relative) != file):
        raise W.Problem('workroom_changed', '会话检出目录或文件位置已变化，请重新打开链接', 409)


# Shell association must only open data. Source and script files can be viewed
# in Modot or passed to an application explicitly selected by the user.
_DEFAULT_OPEN = frozenset(('txt log md markdown csv tsv json ts tsx css xml yaml yml toml '
                           'pdf rtf docx xlsx pptx odt ods odp png jpg jpeg gif webp bmp ico tif tiff '
                           'mp3 wav ogg flac m4a mp4 webm mov mkv').split())


def linked_file(conversation_id, path, resource_id=None, scope_revision=None, *, allow_authorize=False):
    scope_revision, root, relative, file = _linked_path(
        conversation_id, path, resource_id, scope_revision, allow_authorize=allow_authorize,
    )
    workspace = {'path': root['path']}
    read_rel = file.name if root['resourceId'] == 'local' else relative
    revision = ''
    mime_type = 'text/plain'
    try:
        try:
            revision = W.file_read(workspace, read_rel, editor=True)['revision']
            writable = (
                root['resourceId'] != 'local'
                and bool(file.stat().st_mode & 0o222)
                and os.access(file, os.W_OK)
                and os.access(file.parent, os.W_OK)
            )
            mode = 'edit' if writable else 'readonly'
        except W.Problem as error:
            if error.code != 'large_file':
                raise
            page = W.file_text_page(workspace, read_rel, None, '0')
            revision = page['revision']
            mode = 'readonly'
    except W.Problem as error:
        if error.code not in {'binary', 'encoding'}:
            raise
        mode = 'binary'
        mime_type = mimetypes.guess_type(read_rel)[0] or 'application/octet-stream'
    except OSError as error:
        raise W.Problem('file_link_unavailable', '无法读取当前检出目录中的文件', 403) from error
    _check_link_scope(conversation_id, scope_revision, root['path'], read_rel, file)
    return dict(conversationId=conversation_id, resourceId=root['resourceId'], path=relative,
                scopeRevision=scope_revision, revision=revision, mode=mode, mimeType=mime_type,
                absolutePath=str(file), defaultOpen=file.suffix.lower().lstrip('.') in _DEFAULT_OPEN)


# 参数沿用 linked_file 返回的绑定。absolute_path 是页面持有的上次解析结果，
# 读取前重新按会话范围定位文件，并核对两次定位是否指向同一位置。
# 超过 2 MiB 的大文本/Markdown 文件自动回退到 UTF-8 分页读取（支持继续加载下一页）。
def linked_file_content(conversation_id, path, resource_id, scope_revision, absolute_path, *, after=None, revision=None, image=False):
    lookup_path = absolute_path if resource_id == 'local' and absolute_path else path
    scope_revision, root, relative, file = _linked_path(conversation_id, lookup_path, resource_id, scope_revision)
    if Path(absolute_path).resolve() != file:
        raise W.Problem('workroom_changed', '文件位置已变化，请重新打开链接', 409)
    read_rel = file.name if root['resourceId'] == 'local' else relative
    workspace = {'path': root['path']}
    try:
        if image:
            # 会话图片借用工作间现有的图像解码、缩放和文件版本检查，不另开本机文件通道。
            content = W.workspace_file_page(workspace, read_rel, None, '0', 'preview')
        elif after is not None:
            content = W.file_text_page(workspace, read_rel, revision, str(after))
        else:
            try:
                content = W.file_read(workspace, read_rel)
            except W.Problem as error:
                if error.code != 'large_file':
                    raise
                content = W.file_text_page(workspace, read_rel, None, '0')
    except OSError as error:
        raise W.Problem('file_link_unavailable', '无法读取当前检出目录中的文件', 403) from error
    _check_link_scope(conversation_id, scope_revision, root['path'], read_rel, file)
    return content



# 一次运行可请求打开一个当前授权的文件。只有前台工作间确认后才记为打开。
def _checkout_comparison(root, comparison):
    path = Path(root["path"])
    if comparison["directory"]:
        path = W.file_path_from_root(path, comparison["directory"])
    try:
        result = W.git({"path":str(path)}, ["rev-parse", "HEAD"], check=False)
        actual = result.stdout.decode("ascii", errors="replace").strip()
        head = actual if not result.returncode and re.fullmatch("[a-f0-9]{40}", actual) else None
    except (OSError, subprocess.SubprocessError, W.Problem):
        head = None
    return dict(checkoutPath=str(path), localHead=head, prHead=comparison["head"],
                matches=bool(head and head == comparison["head"]))


def request_file_open(session, root, path, resource_id=None, *, github=None, line=None):
    from . import code_service, tools

    source = tools.current_call()
    ident = session.dir.name
    if not source or source.get("sessionId") != ident or source.get("runId") != session.run_id:
        raise W.Problem("workroom_identity", "打开工作间文件需要当前会话的动作身份", 403)
    target = linked_file(ident, path, resource_id, allow_authorize=True)
    comparison = github.file_comparison(target) if github and target["resourceId"] != "local" else None
    if line is not None and (type(line) is not int or line < 1):
        raise W.Problem("workroom_line", "文件行号须为正整数。")
    if target["resourceId"] != "local":
        code_service.context_resource(root, target["resourceId"], register_workspace=False)
    state_path = session.dir / "workroom-open.json"
    lock_path = session.dir / "workroom-open.lock"
    request_id = uuid.uuid4().hex
    deadline = time.time() + 12
    keep = ("conversationId", "resourceId", "path", "scopeRevision", "revision")
    if target["resourceId"] == "local":
        keep = (*keep, "absolutePath", "mode", "mimeType")
    target = {key: target[key] for key in keep if key in target}
    if line:
        target["line"] = line
    with FileLock(lock_path, timeout=1):
        prior = W.read(state_path)
        if prior.get("state") in {"requested", "claimed"} and prior.get("expiresAt", 0) > time.time():
            raise W.Problem("workroom_open_busy", "工作间正在打开另一个文件", 409)
        W.atomic_json(state_path, dict(id=request_id, runId=session.run_id, state="requested",
                                        expiresAt=deadline, target=target, comparison=comparison))
    session.emit("workroom_open_requested", workroomOpen=dict(id=request_id, expiresAt=deadline))
    should_stop = tools.current_stop()
    while time.time() < deadline:
        state = W.read(state_path)
        if state.get("id") != request_id:
            break
        if state.get("state") == "opened":
            return dict(ok=True, path=target["path"], workroomTabOpened=True,
                        **({"gitComparison":state["gitComparison"]} if state.get("gitComparison") else {}))
        if state.get("state") == "failed" or (should_stop and should_stop()):
            break
        time.sleep(0.1)
    with FileLock(lock_path, timeout=1):
        state = W.read(state_path)
        if state.get("id") == request_id and state.get("state") in {"requested", "claimed"}:
            W.atomic_json(state_path, dict(state, state="failed"))
    return dict(ok=False, code="workroom_open_unconfirmed", path=target["path"],
                workroomTabOpened=False, error="没有收到当前工作间的文件标签页确认。")


def file_open_response(body):
    if (set(body) - {"conversationId", "id", "state", "_request_id"}
            or not isinstance(body.get("conversationId"), str)
            or not isinstance(body.get("id"), str)
            or body.get("state") not in ("claimed", "opened", "failed")):
        raise W.Problem("workroom_open_arguments", "工作间打开文件回执参数无效")
    from . import paths, runtime

    ident = projects.conversation(body.get("conversationId"))["id"]
    directory = paths.data_root() / "runs" / ident
    state_path = directory / "workroom-open.json"
    outcome = body["state"]
    with FileLock(directory / "workroom-open.lock", timeout=1, create_parent=False):
        record = W.read(state_path)
        expected = "requested" if outcome == "claimed" else "claimed"
        if (not record or record.get("id") != body.get("id") or record["state"] != expected
                or record["expiresAt"] <= time.time()):
            raise W.Problem("workroom_open_expired", "工作间打开请求已处理或已过期", 409)
        target = record["target"]
        if outcome != "failed":
            live = runtime.status(directory)
            if not live.get("active") or live.get("state") != "running" or live.get("run_id") != record["runId"]:
                raise W.Problem("workroom_open_expired", "原运行已结束或无法核对，工作间没有执行这次请求", 409)
            _, root, _, _ = _linked_path(
                ident,
                target.get("absolutePath") or target["path"],
                target["resourceId"],
                target["scopeRevision"],
            )
            if record.get("comparison"):
                record["gitComparison"] = target["gitComparison"] = _checkout_comparison(root, record["comparison"])
                if not target["gitComparison"]["matches"]:
                    target.pop("line", None)
        W.atomic_json(state_path, dict(record, state=outcome))
    return target if outcome == "claimed" else dict(ok=True)

def route(method, parts, query, body):
    if parts == ['file-open-response'] and method == 'POST':
        return 200, file_open_response(body)
    if parts == ['folders']:
        from . import work_folders
        if method == 'GET': return 200, work_folders.settings()
        if method == 'POST':
            if 'conversationId' in body:
                return 200, work_folders.ensure_conversation(body['conversationId'])
            if body.get('useDefault') is True:
                return 200, work_folders.configure(None, create_default=True)
            return 200, work_folders.configure(body.get('path'))
    if parts == ['locations', 'resolve'] and method == 'POST':
        from . import session_folders
        return 200, session_folders.resolve_location(body)
    if not parts and method == 'GET':
        if set(query) - {'conversationId', 'projectId'}:
            raise W.Problem('workroom_arguments', '工作间查询包含未知字段')
        return 200, context((query.get('conversationId') or [None])[0],
                            (query.get('projectId') or [None])[0])
    if parts == ['attach-repository'] and method == 'POST':
        from .code_service import RuntimeView
        return 200, projects.attach_repository(body.get("conversationId"), body, RuntimeView())
    if parts == ['open'] and method == 'POST':
        return 200, open_root(body)
    if parts == ['linked-file', 'authorize'] and method == 'POST':
        return 200, authorize_linked_file(body)
    if parts in (['linked-file'], ['linked-file', 'content'], ['linked-file', 'image']) and method == 'GET':
        basic = {'conversationId', 'path'}
        bound = basic | {'resourceId', 'scopeRevision'}
        if parts == ['linked-file']:
            # 轮次变更知道资源编号，首次点击时由当前会话解析 scopeRevision。
            allowed = (basic, basic | {'resourceId'}, bound)
        else:
            content_base = bound | {'absolutePath'}
            allowed = (content_base,) if parts[-1] == 'image' else (content_base, content_base | {'after', 'revision'})
        if set(query) not in allowed or any(len(values) != 1 or not values[0] for values in query.values()):
            raise W.Problem('workroom_arguments', '文件链接查询需要有效的会话、路径和检出目录')
        if parts == ['linked-file']:
            args = [query[key][0] for key in ('conversationId', 'path', 'resourceId', 'scopeRevision') if key in query]
            return 200, linked_file(*args)
        return 200, linked_file_content(
            query['conversationId'][0],
            query['path'][0],
            query['resourceId'][0],
            query['scopeRevision'][0],
            query['absolutePath'][0],
            image=parts[-1] == 'image',
            after=query['after'][0] if 'after' in query else None,
            revision=query['revision'][0] if 'revision' in query else None,
        )
    raise W.Problem('not_found', '没有这个工作间接口', 404)
