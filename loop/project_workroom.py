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
import urllib.parse
import uuid

from .filelock import FileLock
from . import baseline, media_stream, permissions, projects, workbench as W
from .windows_paths import io_path, resolve_path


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


def _same_resolved_path(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a)) == os.path.normcase(str(b))


def _is_owned_attachment_file(conversation_id, candidate):
    """仅当路径精确匹配当前会话已登记的合法上传附件文件时返回 True，绝不放开 runs/ 下其他内部记录。"""
    try:
        thread = projects.conversation(conversation_id)
    except Exception:
        return False
    atts = thread.get('attachments') or {}
    if not isinstance(atts, dict) or not atts:
        return False
    try:
        cand_res = Path(candidate).resolve(strict=False)
    except OSError:
        return False
    att_root = W.home().resolve() / 'attachments' / str(conversation_id)
    for rid, meta in atts.items():
        if not isinstance(meta, dict) or meta.get('status') != 'ready':
            continue
        fname = str(meta.get('file') or meta.get('name') or '').strip()
        if fname:
            expected = (att_root / str(rid) / fname).resolve(strict=False)
            if _same_resolved_path(cand_res, expected):
                return True
        raw_p = str(meta.get('path') or '').strip()
        if raw_p:
            p_obj = Path(raw_p).resolve(strict=False)
            if _same_resolved_path(cand_res, p_obj) or (fname and _same_resolved_path(cand_res, (p_obj / fname).resolve(strict=False))):
                return True
    return False


def _find_owned_attachment_by_name(conversation_id, filename):
    """当模型用裸文件名（如 `image.png`）引用本会话上传的附件时，仅在本会话自身 ready 附件中按最新上传时间定位。"""
    name_clean = str(filename or '').strip()
    if not name_clean or '/' in name_clean or '\\' in name_clean:
        return None
    try:
        thread = projects.conversation(conversation_id)
    except Exception:
        return None
    atts = thread.get('attachments') or {}
    if not isinstance(atts, dict) or not atts:
        return None
    att_root = W.home().resolve() / 'attachments' / str(conversation_id)
    hits = []
    norm_name = os.path.normcase(name_clean)
    for rid, meta in atts.items():
        if not isinstance(meta, dict) or meta.get('status') != 'ready':
            continue
        fname = str(meta.get('file') or meta.get('name') or '').strip()
        disp = str(meta.get('name') or fname).strip()
        if os.path.normcase(fname) != norm_name and os.path.normcase(disp) != norm_name:
            continue
        cand = None
        raw_p = str(meta.get('path') or '').strip()
        if raw_p:
            p_obj = Path(raw_p)
            if p_obj.is_file():
                cand = p_obj
            elif fname and (p_obj / fname).is_file():
                cand = p_obj / fname
        if cand is None and fname:
            alt = att_root / str(rid) / fname
            if alt.is_file():
                cand = alt
        if cand is not None:
            hits.append((float(meta.get('uploadedAt') or 0.0), cand))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0], reverse=True)
    return hits[0][1]


def _is_local_drive_path(resolved: Path) -> bool:
    if os.name != 'nt':
        return True
    import ctypes
    from . import repository_staging
    return repository_staging._kernel().GetDriveTypeW(ctypes.c_wchar_p(resolved.anchor)) in {2, 3, 5, 6}


_FILE_URI_RE = re.compile(
    r'file:///([^\s"\'`<>()[\]{}，。；：、！？（）【】《》“”‘’]+)',
    re.IGNORECASE,
)
_QUOTED_LOCAL_PATH_RE = re.compile(
    r'["\'`]((?:[A-Za-z]:[\\/]|/(?:Users|home|Volumes|mnt|tmp|var|opt|private|srv|data|media|workspace)/)[^"\'`\r\n<>|?*]{1,380})["\'`]'
)
_WIN_LOCAL_PATH_RE = re.compile(
    r'(?<![A-Za-z0-9_])([A-Za-z]:[\\/][^\r\n\t"\'`<>|?*，。；：、！？（）【】《》“”‘’]{1,380})'
)
_POSIX_LOCAL_PATH_RE = re.compile(
    r'(?:(?<=^)|(?<=[\s(\[{=:,]))(/(?:Users|home|Volumes|mnt|tmp|var|opt|private|srv|data|media|workspace)/[^\r\n\t"\'`<>|?*，。；：、！？（）【】《》“”‘’]{1,380})'
)
_SKIP_EVENT_KEYS = frozenset({'png', 'data', 'base64', 'image', 'bytes', 'hash', 'signature', 'stdout_b64', 'stderr_b64'})
_MAX_CANDIDATE_DIRS = 24
_EVENTS_TAIL_BYTES = 512 * 1024


def _trim_path_token(raw: str) -> str:
    cleaned = str(raw or '').strip().rstrip('.,;:!?)]}>')
    cleaned = re.sub(r'(?:#L[1-9]\d*|:[1-9]\d*(?::[1-9]\d*)?)$', '', cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def _probe_path_to_dir(raw: str):
    cleaned = _trim_path_token(raw)
    if not cleaned or '..' in Path(cleaned).parts:
        return None
    attempts = [cleaned]
    if ' ' in cleaned or '\t' in cleaned:
        cur = cleaned
        for _ in range(4):
            idx = max(cur.rfind(' '), cur.rfind('\t'))
            if idx <= 2:
                break
            cur = _trim_path_token(cur[:idx])
            if cur and cur not in attempts:
                attempts.append(cur)
        first = _trim_path_token(cleaned.split()[0])
        if first and first not in attempts:
            attempts.append(first)
    for item in attempts:
        try:
            p = Path(item)
            if not p.is_absolute() or '..' in p.parts:
                continue
            if p.is_dir():
                return p
            if p.is_file():
                return p.parent
        except OSError:
            continue
    for item in (attempts[0], attempts[-1]):
        try:
            p = Path(item)
            if p.is_absolute() and '..' not in p.parts and p.parent != p and p.parent.is_dir():
                return p.parent
        except OSError:
            continue
    return None


def _extract_local_dirs_from_text(text: str):
    if not isinstance(text, str) or not text:
        return []
    if len(text) > 16384:
        text = text[:8192] + '\n' + text[-8192:]
    raw_hits = []
    for match in _FILE_URI_RE.finditer(text):
        decoded = urllib.parse.unquote(match.group(1))
        if decoded and not re.match(r'^[A-Za-z]:[/\\]', decoded) and not decoded.startswith('/'):
            decoded = '/' + decoded
        raw_hits.append(decoded)
    for pattern in (_QUOTED_LOCAL_PATH_RE, _WIN_LOCAL_PATH_RE, _POSIX_LOCAL_PATH_RE):
        for match in pattern.finditer(text):
            raw_hits.append(match.group(1))
            if len(raw_hits) >= 64:
                break
        if len(raw_hits) >= 64:
            break
    dirs = []
    for raw in raw_hits:
        found = _probe_path_to_dir(raw)
        if found is not None:
            dirs.append(found)
    return dirs


def _collect_event_strings(obj, out, *, depth=0):
    if depth > 4 or len(out) >= 64:
        return
    if isinstance(obj, str):
        if len(obj) >= 3 and (':\\' in obj or ':/' in obj or '/' in obj):
            out.append(obj)
        return
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _SKIP_EVENT_KEYS:
                continue
            _collect_event_strings(value, out, depth=depth + 1)
            if len(out) >= 64:
                return
    elif isinstance(obj, list):
        for item in obj[:32]:
            _collect_event_strings(item, out, depth=depth + 1)
            if len(out) >= 64:
                return


def _conversation_candidate_dirs(conversation_id):
    """收集当前会话合法引用过的外部本机目录（仅限本会话附件来源、会话工作目录、已授权目录及本会话事件中显式出现的本地路径）。"""
    try:
        thread = projects.conversation(conversation_id)
    except Exception:
        return []
    if thread.get('readonlyEvidence') or thread.get('subtaskOf'):
        return []

    att_store_root = (W.home().resolve() / 'attachments').resolve(strict=False)
    runs_root = (W.P.data_root().resolve() / 'runs').resolve(strict=False)
    dirs = []
    seen = set()

    def add_dir(raw_dir):
        if len(dirs) >= _MAX_CANDIDATE_DIRS or raw_dir is None:
            return
        try:
            p = Path(raw_dir).expanduser()
            if not p.is_absolute() or '..' in p.parts:
                return
            resolved = p.resolve(strict=True)
            if not resolved.is_dir():
                return
            if resolved.is_relative_to(att_store_root) or resolved.is_relative_to(runs_root):
                return
            if not _is_local_drive_path(resolved):
                return
            if baseline.hit('read', resolved):
                return
            key = os.path.normcase(str(resolved))
            if key in seen:
                return
            seen.add(key)
            dirs.append(resolved)
        except (OSError, RuntimeError, ValueError):
            return

    # 1. 本会话 ready 附件的外部原始目录（如用户从本地文件夹拖入/引用的文件所在目录），按最新上传优先。
    atts = thread.get('attachments') or {}
    if isinstance(atts, dict) and atts:
        ready_atts = [
            meta for meta in atts.values()
            if isinstance(meta, dict) and meta.get('status') == 'ready'
        ]
        ready_atts.sort(key=lambda item: float(item.get('uploadedAt') or 0.0), reverse=True)
        for meta in ready_atts:
            for field in ('path', 'copiedFrom'):
                val = str(meta.get(field) or '').strip()
                if not val:
                    continue
                p_obj = Path(val)
                if p_obj.is_dir():
                    add_dir(p_obj)
                elif p_obj.is_file():
                    add_dir(p_obj.parent)
                elif p_obj.parent != p_obj and p_obj.parent.is_dir():
                    add_dir(p_obj.parent)

    # 2. 本会话已显式授权的目录（session_grants 中的 local-dir-read），按最新授权优先。
    try:
        with permissions.database() as db:
            rows = db.execute(
                "SELECT target FROM session_grants WHERE session=? AND kind='local-dir-read' ORDER BY created_at DESC LIMIT 12",
                (conversation_id,),
            ).fetchall()
        for (target_dir,) in rows:
            add_dir(target_dir)
    except Exception:
        pass

    # 3. 本会话工作目录与已落盘的会话资产目录（纯只读查询，绝不修改 registry 或新建目录）。
    work_res = thread.get('workResource')
    if isinstance(work_res, dict) and work_res.get('path'):
        add_dir(work_res['path'])
    saved_sdir = thread.get('sessionDir')
    if isinstance(saved_sdir, str) and saved_sdir:
        sdir = Path(saved_sdir)
        if sdir.is_dir():
            add_dir(sdir)
            if (sdir / 'assets').is_dir():
                add_dir(sdir / 'assets')

    # 4. 本会话自身 events.jsonl 中显式出现过的本地路径所在目录（倒序扫描尾部 512 KiB，最新优先）。
    events_path = W.P.data_root() / 'runs' / str(conversation_id) / 'events.jsonl'
    if events_path.is_file() and len(dirs) < _MAX_CANDIDATE_DIRS:
        try:
            size = events_path.stat().st_size
            with events_path.open('rb') as stream:
                if size > _EVENTS_TAIL_BYTES:
                    stream.seek(size - _EVENTS_TAIL_BYTES)
                    stream.readline()
                raw_lines = stream.read().decode('utf-8', errors='replace').splitlines()
            for line in reversed(raw_lines[-240:]):
                if len(dirs) >= _MAX_CANDIDATE_DIRS:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                texts = []
                _collect_event_strings(row, texts)
                for text in texts:
                    for found_dir in _extract_local_dirs_from_text(text):
                        add_dir(found_dir)
                        if len(dirs) >= _MAX_CANDIDATE_DIRS:
                            break
                    if len(dirs) >= _MAX_CANDIDATE_DIRS:
                        break
        except OSError:
            pass

    return dirs


def _candidate_exists_or_is_link(path: Path) -> bool:
    if media_stream._is_link_or_junction(path):
        return True
    try:
        return io_path(path).exists()
    except OSError:
        return False


def _find_conversation_external_path(conversation_id, target: Path, *, reject_links=False):
    """按本会话合法关联过的外部目录查找相对/裸文件名路径，严格防越界与底线拦截。"""
    if target.is_absolute() or not target.parts or '..' in target.parts:
        return None
    if any(part.lower() == '.git' for part in target.parts):
        return None
    link_hit = False
    for base in _conversation_candidate_dirs(conversation_id):
        try:
            raw_cand = base / target
            if reject_links and media_stream.has_link_or_junction(raw_cand, stop_at=base):
                if _candidate_exists_or_is_link(raw_cand):
                    link_hit = True
                continue
            cand = raw_cand.resolve(strict=True)
            if not cand.is_relative_to(base):
                continue
            if not (cand.is_file() or cand.is_dir()):
                continue
            if baseline.hit('read', cand):
                continue
            return cand
        except (OSError, RuntimeError, ValueError):
            continue
    if link_hit:
        raise W.Problem('resource_denied', '符号链接或目录联接不支持流式视频播放', 403)
    return None


def _validate_local_file_path(conversation_id, raw_path, *, allow_dir=True):
    """校验本机绝对文件或目录路径本身是否合法、存在、非网络位置、未触及硬底线且所属会话允许查看。"""
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 4096 or any(ord(c) < 32 for c in raw_path):
        raise W.Problem('invalid_file_link', '文件链接须包含会话和有效路径')
    target = Path(raw_path).expanduser()
    if not target.is_absolute() or '..' in target.parts:
        raise W.Problem('file_link_unavailable', '当前检出目录没有这个可读取文件', 404)
    if os.name == 'nt':
        if (len(target.drive) != 2 or target.drive[1:] != ':'
                or any(os.path.isreserved(part) or ':' in part for part in target.parts[1:])):
            raise W.Problem('invalid_file_link', '请提供普通本机文件的绝对路径', 403)
    owned_att = _is_owned_attachment_file(conversation_id, target)
    att_store_root = (W.home().resolve() / 'attachments').resolve(strict=False)
    target_res = target.resolve(strict=False)
    if target_res.is_relative_to(att_store_root) and not owned_att:
        raise W.Problem('resource_denied', '附件仅限所属会话只读查看，禁止跨会话打开', 403)
    # 在探测文件是否存在之前先过一次硬底线检查，避免通过 404/403 差异反推敏感文件是否存在。
    if hit := baseline.hit('read', target_res, scoped_app_resource=owned_att):
        raise W.Problem('resource_denied', f"路径触及安全底线（{hit.get('why', '受保护路径')}），禁止打开", 403)
    try:
        resolved = target.resolve(strict=True)
    except OSError:
        raise W.Problem('file_link_unavailable', '所给本机文件不存在或不可访问', 404) from None
    if not _is_local_drive_path(resolved):
        raise W.Problem('network_path', '这是网络位置，不能作为本机文件直接打开', 403)
    if not (resolved.is_file() or (allow_dir and resolved.is_dir())):
        raise W.Problem('file_link_unavailable', '所给本机路径不是普通文件', 404)
    owned_att = _is_owned_attachment_file(conversation_id, resolved)
    if hit := baseline.hit('read', resolved, scoped_app_resource=owned_att):
        raise W.Problem('resource_denied', f"路径触及安全底线（{hit.get('why', '受保护路径')}），禁止打开", 403)
    thread = projects.conversation(conversation_id)
    if thread.get('readonlyEvidence') or thread.get('subtaskOf'):
        raise W.Problem('file_link_unavailable', '历史或子任务会话不能打开外部本机文件', 403)
    return resolved


def _resolve_local_file(conversation_id, raw_path, *, scope_revision='local', allow_authorize=False):
    """在完全访问、帮我批准或本会话已授权时，允许以只读方式解析本机任意非底线绝对文件或目录路径。"""
    resolved = _validate_local_file_path(conversation_id, raw_path, allow_dir=True)
    owned_att = _is_owned_attachment_file(conversation_id, resolved)
    mode = permissions.effective_mode() if allow_authorize else permissions.profile(conversation_id)['mode']
    grant_dir = resolved if resolved.is_dir() else resolved.parent
    parent = str(grant_dir)
    scope = dict(kind='local-dir-read', target=parent, label=f"本会话允许查看目录 {grant_dir.name or parent}")
    if scope_revision != 'local':
        if not _local_once_allowed(conversation_id, scope_revision, resolved):
            raise W.Problem('file_link_unavailable', '本次批准不适用于这个文件', 404)
    elif mode == 'ask' and not owned_att and not permissions.has_session_grant(conversation_id, scope):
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
    root_path = str(resolved) if resolved.is_dir() else str(resolved.parent)
    return scope_revision, {'resourceId': 'local', 'path': root_path}, str(resolved), resolved


def authorize_linked_file(body):
    """用户手动点击外部文件或目录链接后，在「请求批准」档下签发单次只读句柄或本会话目录只读白名单。"""
    if (not isinstance(body, dict)
            or set(body) - {'conversationId', 'path', 'scope', '_request_id'}
            or not isinstance(body.get('conversationId'), str) or not body['conversationId']
            or not isinstance(body.get('path'), str) or not body['path']):
        raise W.Problem('workroom_arguments', '手动授权外部文件链接需要有效的会话与路径')
    grant_scope = body.get('scope', 'once')
    if grant_scope not in {'once', 'session'}:
        raise W.Problem('workroom_arguments', '授权范围须为 once 或 session')
    conversation_id = body['conversationId']
    raw_path = body['path']
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        if ('..' in target.parts or (target.anchor and not target.is_absolute())
                or any(':' in piece for piece in target.parts if piece != target.anchor)):
            raise W.Problem('invalid_file_link', '请提供有效的本机文件路径', 403)
        found = _find_conversation_external_path(conversation_id, target)
        if found is None:
            raise W.Problem('file_link_unavailable', '当前会话未定位到该本机文件或目录', 404)
        raw_path = str(found)
    resolved = _validate_local_file_path(conversation_id, raw_path, allow_dir=True)
    grant_dir = resolved if resolved.is_dir() else resolved.parent
    parent = str(grant_dir)
    current_prof = permissions.profile(conversation_id)
    if current_prof['mode'] != 'ask':
        return linked_file(conversation_id, str(resolved), 'local', 'local')
    now = time.time()
    grant_id = uuid.uuid4().hex
    action = dict(kind='open-local-file', path=str(resolved), directory=parent)
    encoded = json.dumps(action, sort_keys=True, ensure_ascii=False, allow_nan=False)
    scope_obj = dict(kind='local-dir-read', target=parent, label=f"本会话允许查看目录 {grant_dir.name or parent}")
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


def _linked_path(
    conversation_id,
    path,
    resource_id=None,
    scope_revision=None,
    *,
    allow_authorize=False,
    reject_links=False,
):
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
    dir_matches = []
    link_hits = []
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
                raw_candidate = base / Path(relative)
                if reject_links and media_stream.has_link_or_junction(raw_candidate, stop_at=base):
                    if _candidate_exists_or_is_link(raw_candidate):
                        link_hits.append((root, relative, raw_candidate))
                    continue
                file = W.file_path_from_root(base, relative)
                if file.is_file():
                    matches.append((root, relative, file))
                elif file.is_dir():
                    dir_matches.append((root, relative, file))
            except (W.Problem, OSError, RuntimeError):
                continue
    if not matches:
        if dir_matches:
            if target.is_absolute():
                dir_matches.sort(key=lambda match: len(Path(match[0]['path']).parts), reverse=True)
                return view['scopeRevision'], *dir_matches[0]
            if len(dir_matches) == 1:
                return view['scopeRevision'], *dir_matches[0]
            raise W.Problem('ambiguous_file_link', '多个检出目录中有同名目录，请使用完整路径', 409)
        # 路径不在当前绑定目录里时，如果是本机绝对路径且当前档位/授权允许，则作为本机文件或目录打开（受硬底线保护）。
        if resource_id is None and target.is_absolute():
            if link_hits:
                raise W.Problem('resource_denied', '符号链接或目录联接不支持流式视频播放', 403)
            return _resolve_local_file(conversation_id, path, allow_authorize=allow_authorize)
        # 若模型以裸文件名（如 image.png）引用当前会话自己上传的附件，允许在所属会话的 ready 附件中定位打开。
        if resource_id is None and not target.is_absolute() and len(target.parts) == 1:
            owned_by_name = _find_owned_attachment_by_name(conversation_id, target.parts[0])
            if owned_by_name is not None:
                return _resolve_local_file(conversation_id, str(owned_by_name), allow_authorize=allow_authorize)
        # 若模型以裸文件名或相对路径引用本会话关联过的外部目录中的文件或目录，按相同权限档位定位打开。
        if resource_id is None and not target.is_absolute():
            found_external = _find_conversation_external_path(
                conversation_id, target, reject_links=reject_links
            )
            if found_external is not None:
                return _resolve_local_file(conversation_id, str(found_external), allow_authorize=allow_authorize)
        if link_hits:
            raise W.Problem('resource_denied', '符号链接或目录联接不支持流式视频播放', 403)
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
        owned_att = _is_owned_attachment_file(conversation_id, file)
        if baseline.hit('read', file, scoped_app_resource=owned_att) or not (file.is_file() or file.is_dir()):
            raise W.Problem('file_link_unavailable', '本机文件已不可读取', 403)
        return
    if (context(conversation_id)['scopeRevision'] != scope_revision
            or W.file_path_from_root(Path(base), relative) != file):
        raise W.Problem('workroom_changed', '会话检出目录或文件位置已变化，请重新打开链接', 409)


# Shell association must only open data. Source and script files can be viewed
# in Modot or passed to an application explicitly selected by the user.
_DEFAULT_OPEN = frozenset(('txt log md markdown csv tsv json ts tsx css xml yaml yml toml ini cfg conf '
                           'html htm svg epub srt ass vtt sha256 sha1 md5 '
                           'pdf rtf doc docx xls xlsx ppt pptx odt ods odp '
                           'zip rar 7z tar gz tgz bz2 xz '
                           'png jpg jpeg gif webp bmp ico tif tiff avif '
                           'mp3 wav ogg flac m4a aac mp4 webm mov mkv avi m4v').split())


def linked_file(conversation_id, path, resource_id=None, scope_revision=None, *, allow_authorize=False):
    scope_revision, root, relative, file = _linked_path(
        conversation_id, path, resource_id, scope_revision, allow_authorize=allow_authorize,
    )
    if file.is_dir():
        read_rel = '.' if root['resourceId'] == 'local' else relative
        _check_link_scope(conversation_id, scope_revision, root['path'], read_rel, file)
        return dict(conversationId=conversation_id, resourceId=root['resourceId'], path=relative,
                    scopeRevision=scope_revision, revision='', mode='directory', mimeType='inode/directory',
                    absolutePath=str(file), defaultOpen=True)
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
        mime_type = (
            media_stream.video_mime_for_path(read_rel)
            or mimetypes.guess_type(read_rel)[0]
            or 'application/octet-stream'
        )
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
    if file.is_dir():
        raise W.Problem('file_link_unavailable', '目录不能按文件内容读取，请在文件管理器中打开', 400)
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

def linked_file_video_ticket(body):
    """复用 linked_file / linked_file_content 同一套权限与路径边界，为受控本地/工作区视频签发单文件流票据。"""
    allowed = {'conversationId', 'path', 'resourceId', 'scopeRevision', 'absolutePath', '_request_id'}
    if not isinstance(body, dict) or (set(body) - allowed):
        raise W.Problem('workroom_arguments', '视频流票据请求包含未知字段')
    conversation_id = body.get('conversationId')
    path = body.get('path')
    if not isinstance(conversation_id, str) or not conversation_id or not isinstance(path, str) or not path:
        raise W.Problem('workroom_arguments', '视频流票据请求需要有效的会话与文件路径')

    def _opt_str(key):
        val = body.get(key)
        if val is None or val == '':
            return None
        if not isinstance(val, str):
            raise W.Problem('workroom_arguments', f'参数 {key} 须为字符串')
        return val

    resource_id = _opt_str('resourceId')
    scope_revision = _opt_str('scopeRevision')
    absolute_path = _opt_str('absolutePath')

    if absolute_path is not None:
        if len(absolute_path) > 4096 or any(ord(c) < 32 for c in absolute_path):
            raise W.Problem('invalid_file_link', '文件链接须包含有效绝对路径', 403)
        abs_target = Path(absolute_path).expanduser()
        if not abs_target.is_absolute() or '..' in abs_target.parts:
            raise W.Problem('invalid_file_link', '文件链接须包含有效绝对路径', 403)
        media_stream.check_no_link_or_junction(abs_target)

    lookup_path = absolute_path if resource_id == 'local' and absolute_path else path
    if len(lookup_path) > 4096 or any(ord(c) < 32 for c in lookup_path):
        raise W.Problem('invalid_file_link', '文件链接须包含会话和有效路径', 403)
    raw_target = Path(lookup_path).expanduser()
    if any(part.lower() == '.git' for part in raw_target.parts):
        raise W.Problem('invalid_path', '工作区文件接口不提供 Git 元数据', 403)
    if os.name == 'nt' and any(':' in piece for piece in raw_target.parts if piece != raw_target.anchor):
        raise W.Problem('invalid_file_link', '文件链接须指向普通有效文件', 403)

    if resource_id is not None and resource_id != 'local':
        view = context(conversation_id)
        if scope_revision is not None and scope_revision != view['scopeRevision']:
            raise W.Problem('workroom_changed', '会话检出目录已变化，请重新打开链接', 409)
        if view['status'] != 'ready' or not any(r['resourceId'] == resource_id for r in view['roots']):
            raise W.Problem('resource_denied', '此代码目录不属于当前工作间范围', 403)

    if raw_target.is_absolute():
        media_stream.check_no_link_or_junction(raw_target)

    try:
        resolved_scope_rev, root, relative, file = _linked_path(
            conversation_id,
            lookup_path,
            resource_id,
            scope_revision,
            allow_authorize=False,
            reject_links=True,
        )
    except W.Problem as error:
        if error.code == 'local_file_approval_required':
            raise W.Problem(error.code, error.message, 403) from None
        if (
            (resource_id == 'local' or (scope_revision and scope_revision.startswith('local:')))
            and error.code == 'file_link_unavailable'
            and '本次批准不适用于这个文件' in error.message
        ):
            raise W.Problem('resource_denied', error.message, 403) from None
        raise

    if root['resourceId'] != 'local':
        base = Path(root['path'])
        media_stream.check_no_link_or_junction(base / Path(relative), stop_at=base)
    else:
        if raw_target.is_absolute():
            media_stream.check_no_link_or_junction(raw_target)
        else:
            for cand_dir in _conversation_candidate_dirs(conversation_id):
                cand = cand_dir / raw_target
                try:
                    if _candidate_exists_or_is_link(cand) and _same_resolved_path(
                        resolve_path(cand, strict=False), file
                    ):
                        media_stream.check_no_link_or_junction(cand, stop_at=cand_dir)
                except OSError:
                    continue
    media_stream.check_no_link_or_junction(file)

    if absolute_path is not None:
        try:
            abs_resolved = resolve_path(Path(absolute_path).expanduser(), strict=True)
        except OSError:
            raise W.Problem('workroom_changed', '文件位置已变化，请重新打开链接', 409) from None
        if not _same_resolved_path(abs_resolved, file):
            raise W.Problem('workroom_changed', '文件位置已变化，请重新打开链接', 409)

    if file.is_dir():
        raise W.Problem('unsupported_media_type', '目录不支持视频流播放', 400)

    read_rel = file.name if root['resourceId'] == 'local' else relative
    _check_link_scope(conversation_id, resolved_scope_rev, root['path'], read_rel, file)

    stop_at = Path(root['path']) if root['resourceId'] != 'local' else None
    ticket_project_id = ''
    ticket_resource_id = ''
    if root['resourceId'] != 'local':
        thread = projects.conversation(conversation_id)
        ticket_project_id = str(thread.get('projectId') or '')
        ticket_resource_id = str(root.get('originResourceId') or root.get('resourceId') or '')
    return media_stream.issue_ticket(
        file,
        conversation_id=conversation_id,
        kind='linked-file',
        file_name=file.name,
        resource_id=ticket_resource_id,
        project_id=ticket_project_id,
        stop_at=stop_at,
    )


def route(method, parts, query, body):
    if parts == ['file-open-response'] and method == 'POST':
        return 200, file_open_response(body)
    if parts == ['linked-file', 'video-ticket'] and method == 'POST':
        return 200, linked_file_video_ticket(body)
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
