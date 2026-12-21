"""本机任意非底线绝对路径的统一读写、搜索与授权辅助层。

对应产品场景：
- 在「完全访问权限 (`full`)」下，Agent 可直接按绝对路径读取、搜索、编辑、新建本机任意非底线文件，
  不再被强迫必须预先建项目或只给 16 KiB 分块只读；
- 在「帮我批准 (`auto`)」下，非底线本机只读与搜索由规则引擎毫秒级放行，项目外写入弹窗确认（支持本会话记住该目录）；
- 在「请求批准 (`ask`)」下，项目外读写均弹窗确认，支持「批准这一次 / 本会话允许该目录 / 拒绝」；
- 无论哪一档，所有路径一律先过 `baseline.hit()` 硬底线（私钥、浏览器密码、Modot 自身凭据与权限配置、系统关键目录写入永远拒绝）。
"""

from contextlib import ExitStack
import codecs
import ctypes
from itertools import islice
import os
from pathlib import Path
import stat
import time
import uuid

from . import baseline, exclusive_file, leaks, permissions, private_keys, projects, workbench as W
from .conversation_access import live_guard
from .tools import Tool, current_call, current_stop
from .windows_paths import io_path
from .workroom_preview import BYTE_PAGE, binary_block, bytes_page

_PAGE = 16 * 1024
_DIRECTORY_PAGE = 100


def _text_page(stream, offset, text):
    """Restore filtering state without loading the preceding file into memory."""
    filt = private_keys.PrivateKeyFilter()
    decoder = codecs.getincrementaldecoder('utf8')(errors='replace')
    stream.seek(0)
    remaining = offset
    start_line = 1
    while remaining:
        chunk = stream.read(min(65536, remaining))
        if not chunk:
            raise W.Problem('local_file_changed', '读取期间文件发生变化，请重新读取。', 409)
        remaining -= len(chunk)
        start_line += chunk.count(b'\n')
        filt.feed(decoder.decode(chunk, final=remaining == 0))
    inside = bool(filt.end)
    carried = filt.tail if not inside else ''
    result = filt.feed(text) + filt.finish()
    if carried and result.startswith(carried):
        result = result[len(carried):]
    return leaks.redact_source((private_keys.MASK if inside else '') + result), start_line


def _local_path(value):
    """Resolve normal aliases; devices and network shares are not local files."""
    if not isinstance(value, str) or not 0 < len(value) <= 32767 or '\0' in value:
        raise W.Problem('invalid_local_path', '请提供普通本机文件或目录的绝对路径。')
    path = Path(value).expanduser()
    if os.name == 'nt':
        if (not path.is_absolute() or len(path.drive) != 2 or path.drive[1:] != ':'
                or any(os.path.isreserved(part) for part in path.parts[1:])):
            raise W.Problem('invalid_local_path', '请提供普通本机文件或目录的绝对路径。')
    elif not path.is_absolute():
        raise W.Problem('invalid_local_path', '请提供本机文件或目录的绝对路径。')
    path = path.resolve()
    if os.name == 'nt':
        from . import repository_staging
        if repository_staging._kernel().GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) not in {2, 3, 5, 6}:
            raise W.Problem('network_path', '这是网络位置，请通过联网操作访问。', 403)
    return path


def authorize_local_path(path, *, write=False, kind_override=None):
    """核对本机绝对路径是否触及硬底线，并按当前会话权限档位/临时白名单放行或请求批准。"""
    resolved = _local_path(str(path))
    action_type = 'write' if write else 'read'
    if hit := baseline.hit(action_type, resolved):
        raise W.Problem('resource_denied', f"路径触及安全底线（{hit.get('why', '受保护路径')}），禁止{('写入' if write else '读取')}", 403)
    source = current_call() or {}
    session_id = source.get('sessionId')
    if not session_id:
        raise W.Problem('identity_required', '跨目录本机文件操作需要有效会话身份', 403)
    thread = projects.conversation(session_id)
    if thread.get('readonlyEvidence') or (write and thread.get('archived')):
        raise W.Problem('resource_denied', '当前会话不支持此本机文件操作', 403)

    def require_direct_write():
        if write and permissions.sandbox_draft(session_id):
            raise W.Problem('sandbox_draft_scope',
                            '沙箱草稿需要绑定目标代码目录。请先关联并选择该目录，或关闭沙箱草稿后再直接写入。',
                            409)

    require_direct_write()
    directory = str(resolved if resolved.is_dir() else resolved.parent)
    dir_name = Path(directory).name or directory
    scope_kind = 'local-dir-write' if write else 'local-dir-read'
    scope_label = f"本会话允许{'修改' if write else '读取'}目录 {dir_name}"
    session_scope = dict(kind=scope_kind, target=directory, label=scope_label)
    mode = permissions.effective_mode()
    if mode == 'full':
        return resolved
    action_kind = kind_override or ('local-write' if write else 'local-read')
    permissions.authorize(
        dict(kind=action_kind, path=str(resolved), directory=directory),
        session_scope=session_scope,
        validate_live=require_direct_write,
    )
    require_direct_write()
    return resolved


def _backup_local_file(path, raw):
    """写前把原文件留一份本地备份到 Modot 数据目录，方便误改时找回。"""
    try:
        folder = W.home() / 'local-backups'
        io_path(folder).mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M%S')
        dest = folder / f"{stamp}-{uuid.uuid4().hex[:8]}-{path.name}"
        io_path(dest).write_bytes(raw)
        return str(dest)
    except OSError:
        return None


def handle_local(operation, raw_path, args):
    """供 `code_service.invoke()` 在绝对路径落于项目外时无缝分派 inspect / search / edit / write。"""
    from . import code_service as C

    if operation == 'inspect':
        resolved = authorize_local_path(raw_path, write=False, kind_override='local-read')
        if not io_path(resolved).exists():
            raise W.Problem('local_path_missing', '所给本机路径不存在。', 404)
        if io_path(resolved).is_dir():
            return dict(_directory(resolved, int(args.get('offset', 0) or 0), None, '.'), path=str(resolved))
        ws = {'path': str(resolved.parent)}
        forwarded = {k: v for k, v in args.items() if k != 'relative_path'}
        forwarded['relative_path'] = resolved.name
        line, line_count, offset = forwarded.get('line'), forwarded.get('line_count'), forwarded.get('offset')
        if line is not None and offset is not None:
            raise W.Problem('invalid_arguments', 'offset 和 line 只能二选一')
        try:
            page = W.file_read(ws, resolved.name)
        except W.Problem as error:
            if error.code != 'large_file':
                raise
            raw_page = W.file_text_page(ws, resolved.name, line=line, line_count=line_count, cursor=forwarded.get('cursor'))
            return dict(raw_page, ok=True, path=str(resolved), localFile=True)
        page = C._read_code_page(page, forwarded)
        return dict(page, ok=True, path=str(resolved), localFile=True)

    if operation == 'search':
        resolved = authorize_local_path(raw_path, write=False, kind_override='local-search')
        if not io_path(resolved).exists():
            raise W.Problem('local_path_missing', '所给本机搜索路径不存在。', 404)
        base = resolved if io_path(resolved).is_dir() else resolved.parent
        rel = '.' if io_path(resolved).is_dir() else resolved.name
        stopped = current_stop() or (lambda: False)
        forwarded = dict(args, relative_path=rel)
        result = C._search_code({'path': str(base)}, forwarded, stopped)
        return dict(result, basePath=str(base), localFile=True)

    if operation in {'edit', 'write'}:
        resolved = authorize_local_path(raw_path, write=True, kind_override='local-edit' if operation == 'edit' else 'local-write')
        native = io_path(resolved)
        exists = native.exists()
        if exists and native.is_dir():
            raise W.Problem('invalid_local_path', '目标是目录而不是文件。')
        before_raw = native.read_bytes() if exists else None
        before_rev = W.digest(before_raw) if before_raw is not None else None
        expected = args.get('expected_revision')
        if operation == 'edit':
            if before_raw is None:
                raise W.Problem('local_path_missing', '待编辑的本机文件不存在。', 404)
            if expected and expected != before_rev:
                raise W.Problem('revision_conflict', '文件版本已变化，请重新读取后再编辑。', 409)
            edits = args.get('edits')
            if edits is not None:
                after_raw = C.edit_hunks(before_raw, edits)
            else:
                after_raw = C.edit_bytes(before_raw, args.get('old_text'), args.get('new_text'))
        else:
            create = args.get('create') is True
            if create and exists:
                raise W.Problem('file_exists', '目标文件已存在；覆盖请去掉 create 并提供当前 revision。', 409)
            if not create and not exists:
                raise W.Problem('local_path_missing', '目标文件不存在；新建文件请传 create=true。', 404)
            if exists and expected and expected != before_rev:
                raise W.Problem('revision_conflict', '文件版本已变化，请重新读取后再写入。', 409)
            text = args.get('text')
            if not isinstance(text, str):
                raise W.Problem('invalid_arguments', '写入本机文件需要提供 text 正文字符串。')
            after_raw = text.encode('utf-8')
            if len(after_raw) > W.LIMIT:
                raise W.Problem('large_file', '写入正文超过 2 MiB 上限。', 413)
        backup = _backup_local_file(resolved, before_raw) if before_raw is not None else None
        io_path(resolved.parent).mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            exclusive_file.write(resolved, resolved.parent, after_raw, before_rev, W.LIMIT)
        else:
            _write_posix(resolved, after_raw, before_rev, W.LIMIT)
        after_rev = W.digest(after_raw)
        return dict(
            ok=True,
            path=str(resolved),
            localFile=True,
            created=before_raw is None,
            previousRevision=before_rev,
            revision=after_rev,
            bytes=len(after_raw),
            **({'backupPath': backup} if backup else {}),
        )

    raise W.Problem('unsupported_local_operation', f'本机跨目录路径暂不支持操作 {operation}', 400)


def _write_posix(resolved, after_raw, before_rev, limit):
    """Atomic POSIX CAS write using renameatx_np / renameat2; never blindly overwrites."""
    import errno
    import uuid
    from . import posix_publish

    if not isinstance(after_raw, bytes) or len(after_raw) > limit:
        raise W.Problem('large_file', '写入正文超过 2 MiB 上限。', 413)
    if resolved.is_symlink():
        raise W.Problem('linked_file', '符号链接不支持直接覆盖写入。', 403)
    old_key = None
    if before_rev is not None:
        try:
            old_key = posix_publish._observe(resolved, before_rev)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, getattr(errno, 'EMLINK', -1)):
                raise W.Problem('linked_file', '符号链接不支持直接覆盖写入。', 403) from exc
            raise
        if old_key is None:
            raise W.Problem('revision_conflict', '文件版本已变化，请重新读取后再写入。', 409)
    elif os.path.lexists(resolved):
        raise W.Problem('file_exists', '目标文件已存在；覆盖请去掉 create 并提供当前 revision。', 409)
    tmp = resolved.parent / f".modot-local-{uuid.uuid4().hex[:12]}.tmp"
    try:
        with tmp.open('xb') as output:
            output.write(after_raw)
            if before_rev is not None:
                os.fchmod(output.fileno(), resolved.lstat().st_mode & 0o777)
            output.flush()
            os.fsync(output.fileno())
        new_key = posix_publish._observe(tmp, W.digest(after_raw))
        if before_rev is not None and posix_publish._observe(resolved, before_rev) != old_key:
            raise W.Problem('revision_conflict', '文件版本已变化，请重新读取后再写入。', 409)
        posix_publish._rename(tmp, resolved, exchange=before_rev is not None)
        if before_rev is not None:
            try:
                if posix_publish._observe(tmp, before_rev) != old_key:
                    raise W.Problem('revision_conflict', '写入期间文件发生并发变更，已取消。', 409)
            except (OSError, W.Problem):
                if posix_publish._observe(resolved, W.digest(after_raw)) == new_key:
                    posix_publish._rename(tmp, resolved, exchange=True)
                raise
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def _staged(path, thread):
    """Absolute reads must see the same pending edits as the project's terminal."""
    from . import project_task_view
    resources = projects._scope(thread)['resources']
    for row in sorted(resources, key=lambda r: len(r.get('path', '')), reverse=True):
        if row.get('kind') != 'code' or not row.get('path'):
            continue
        root = Path(row['path'])
        if path.is_relative_to(root):
            stage = project_task_view.lookup(thread['id'], row['id'])
            if stage is not None:
                return stage, path.relative_to(root).as_posix()
    return None, None


def _directory(path, offset, stage, relative):
    # Normal directories are streamed. The overlay merges only its touched entries.
    if stage is None:
        with os.scandir(path) as entries:
            names = [entry.name for entry in islice(entries, offset, offset + _DIRECTORY_PAGE + 1)]
    else:
        names = stage.list('' if relative == '.' else relative)[offset:offset + _DIRECTORY_PAGE + 1]
    rows = []
    for name in names[:_DIRECTORY_PAGE]:
        try:
            info = stage.info('/'.join(p for p in (relative, name) if p != '.')) if stage else (path / name).stat()
            row = dict(name=name, kind='directory' if stat.S_ISDIR(info.st_mode) else 'file')
            if row['kind'] == 'file':
                row['bytes'] = info.st_size
            rows.append(row)
        except OSError:
            rows.append(dict(name=name, kind='unavailable'))
    return dict(ok=True, readKind='directory', entries=rows,
                next=offset + _DIRECTORY_PAGE if len(names) > _DIRECTORY_PAGE else None)


def _file(path, backing, offset, view, revision, *, verify_opened=None):
    with backing.open('rb') as stream:
        if verify_opened is not None:
            verify_opened(stream)
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise W.Problem('invalid_local_path', '此位置不是普通文件。')
        stamp = W.file_text_stamp(stream)
        actual = W.digest(repr((str(path), stamp)).encode())
        if revision is not None and revision != actual:
            raise W.Problem('local_file_changed', '文件版本已变化，请重新选择读取位置。', 409)
        size = info.st_size
        if offset > size:
            raise W.Problem('invalid_offset', '读取位置超过文件末尾。')
        stream.seek(offset)
        raw = stream.read(_PAGE if view == 'text' else BYTE_PAGE)
        count = len(raw)
        inspected = 0
        if view == 'bytes' or binary_block(raw, first=offset == 0):
            page = bytes_page(raw, offset, size)
            result = dict(readKind='bytes', hex=page['hex'], next=page['nextOffset'] if page['hasMore'] else None)
        else:
            try:
                text, end = W.decode_utf8_page(raw, offset, size)
            except UnicodeDecodeError:
                page = bytes_page(raw, offset, size, 'encoding')
                result = dict(readKind='bytes', hex=page['hex'], next=page['nextOffset'] if page['hasMore'] else None,
                              notice='此段不是 UTF-8，已返回原始字节，可交给相应格式解析工具。')
            else:
                if offset == 0:
                    text = text.removeprefix('\ufeff')
                text, start_line = _text_page(stream, offset, text)
                inspected = offset
                result = dict(readKind='text', text=text, startLine=start_line, next=end if end < size else None)
        if verify_opened is not None:
            verify_opened(stream)
        if W.file_text_stamp(stream) != stamp:
            raise W.Problem('local_file_changed', '读取期间文件发生变化，请重新读取。', 409)
    return dict(result, ok=True, bytes=size, offset=offset, readBytes=count + inspected,
                pageBytes=count, inspectedPrefixBytes=inspected, contentRead=True, revision=actual)


def install(registry, session):
    def read(local_path, offset=0, view='text', revision=None):
        check = live_guard(session, full=False)
        if (not isinstance(local_path, str) or not 0 < len(local_path) <= 32767 or '\0' in local_path
                or type(offset) is not int or offset < 0 or view not in {'text', 'bytes'}
                or revision is not None and not isinstance(revision, str)):
            raise W.Problem('invalid_arguments', '请填写绝对路径和非负位置；续读使用返回的 next 和 revision。')
        try:
            path = authorize_local_path(local_path, write=False, kind_override='local-read')
            stage, relative = _staged(path, check())
            with ExitStack() as stack:
                if stage is not None:
                    stack.enter_context(stage.lock)
                    stage.guard()
                    if relative == '.':
                        info, backing = stage.info(), path
                    else:
                        backing, info = stack.enter_context(stage.existing(relative))
                else:
                    backing, info = path, path.stat()
                result = (_directory(path, offset, stage, relative) if stat.S_ISDIR(info.st_mode)
                          else _file(path, backing, offset, view, revision))
                check()
                if stage is not None:
                    stage.guard()
                return dict(result, path=str(path), sourceVersion='staged' if stage else 'original')
        except FileNotFoundError:
            raise W.Problem('local_path_missing', '所给本机路径不存在。', 404) from None
        except PermissionError:
            raise W.Problem('local_path_inaccessible', '操作系统拒绝读取此位置。', 403) from None

    registry.add(Tool('read_local_file', '按绝对路径列本机目录或分块读取文件（完全访问/帮我批准直通，请求批准下弹窗确认并可记住本会话目录）。'
                      '每次最多返回 16 KiB 文本，offset/next 是字节位置（目录是条目位置），可直接定位大文件后部。'
                      '续读带回 revision 校验版本；view=bytes 读取二进制字节。项目内自动读取本轮暂存版本。',
                      dict(type='object', properties=dict(local_path=dict(type='string'),
                           offset=dict(type='integer', minimum=0),
                           view=dict(type='string', enum=['text', 'bytes']), revision=dict(type='string')),
                           required=['local_path'], additionalProperties=False),
                      read, zone='offflow', kind='read', readonly=True))
