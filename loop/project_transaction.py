"""Per-task checkout view. Lower files are opened on demand. Only mutations have a journal."""

from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid

from . import directory_generation, exclusive_file, project_file_publish as file_publish, repository_staging as staging, safe_executor, workbench as W
from .filelock import FileLock
from .windows_paths import io_path, resolve_path


def _digest(path):
    with io_path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def _conflict(name):
    return W.Problem('revision_conflict', '项目文件或工作树已变化：' + name, 409)


def _check_path(name):
    if not isinstance(name, str) or '\0' in name:
        raise PermissionError('无效的项目路径')
    path = PureWindowsPath(name) if os.name == 'nt' else Path(name)
    if path.anchor or not path.parts or any(
        part == '..' or os.name == 'nt' and (os.path.isreserved(part) or part.endswith(('.', ' ')))
        or part.lower() in safe_executor.EXCLUDED | safe_executor.SECRET_NAMES
        or part.lower().startswith(('.env', '.modot-record-'))
        or part.lower().endswith(('.pem', '.key', '.pfx', '.p12'))
        for part in path.parts
    ):
        raise PermissionError('此路径不属于可用项目文件')
    return path.as_posix()


def _key(path):
    return list(staging._identity(io_path(path).lstat()))


def _entry_key(name):
    return name.casefold() if os.name == "nt" else name


def _ordinary(info):
    if (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
            or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
        raise PermissionError('不能跟随重解析点、硬链接或特殊文件')


class StageLock:
    """Serialize access to the same journal from a task and its command host."""
    def __init__(self, view):
        self.view = view
        self.thread = threading.RLock()
        self.file = FileLock(view.marker.with_suffix('.lock'))
        self.depth = 0

    def __enter__(self):
        self.thread.acquire()
        try:
            if not self.depth:
                self.file.__enter__()
                try:
                    self.view.refresh()
                except BaseException:
                    self.file.release()
                    raise
            self.depth += 1
        except BaseException:
            self.thread.release()
            raise

    def __exit__(self, *_):
        self.depth -= 1
        try:
            if not self.depth:
                self.file.release()
        finally:
            self.thread.release()


class View:
    entry_key = staticmethod(_entry_key)

    def __init__(self, store, marker, record):
        self.store, self.marker, self.record = store, marker, record
        self.directory = store / marker.stem
        self.project = Path(record['project'])
        self.entries = record['entries']
        self.lock = StageLock(self) if record.get('delivery') else threading.RLock()
        self.marker_stamp = None
        self.guard = lambda: None
        self.path_guard = lambda name,write: None
        self.readonly = False
        self.parent = None
        self.generation = record.get('generation', 0)
        self.verified = None
        self.failed_checks = record.get('failedChecks', {})
        self.latest_test = record.get('latestTest')
        self.verified_test = None
        self.delivery_checks = {}
        self.undo_edits = {}

    @classmethod
    def create(cls, store, project, task, *, delivery=None):
        store, project = Path(store).absolute(), Path(project).absolute()
        store.mkdir(parents=True, exist_ok=True)
        if (project != resolve_path(project, strict=True) or resolve_path(store, strict=True) != store
                or store.is_relative_to(project) or project.is_relative_to(store)):
            raise PermissionError('项目和任务暂存必须是独立的本机目录')
        owner = W.RT.identity(os.getpid())
        if not owner or owner == 'unknown':
            raise W.Problem('owner_unknown', '不能核对任务进程身份', 503)
        key = uuid.uuid4().hex
        path = store / key
        with FileLock(store / 'registry.lock'):
            path.mkdir()
            record = dict(version=1, task=task, project=str(project), rootKey=_key(project),
                          stageKey=_key(path), storeKey=_key(store), pid=os.getpid(), owner=owner,
                          phase='open', entries={}, applying=[])
            if delivery is not None:
                record.update(delivery=delivery, active=True, created=time.time())
            view = cls(store, store / (key + '.json'), record)
            try:
                view.save()
            except BaseException:
                path.rmdir()
                raise
        return view

    def revision(self):
        with self.lock:
            return 'stage:' + self.marker.stem + ':' + str(self.generation)

    def pin_for_check(self):
        """Freeze the staged files and keep the original checkout under observation."""
        with self.lock:
            self._usable()
            generation = directory_generation.generation(self.project)
            if generation is None:
                raise W.Problem('check_source_unobserved', '无法持续核对本次检查的原目录', 409)
            pinned = PinnedCheckView.create(self.store, self.project, self.record['task'])
            try:
                pinned.record['checkOnly'] = True
                pinned.source_generation = generation
                pinned.readonly = True
                pinned.guard, pinned.path_guard = self.guard, self.path_guard
                pinned.output_scope = self.record.get('delivery') or getattr(self, 'output_scope', None)
                with file_publish.storage_write('固定检查材料'):
                    for key, entry in self.entries.items():
                        frozen = {name: entry[name] for name in ('id', 'name', 'kind', 'size')}
                        origin, target = self._data(entry), pinned._data(frozen)
                        if entry['kind'] == 'file':
                            info = io_path(origin).lstat()
                            _ordinary(info)
                            file_publish.require_space(pinned.directory, info.st_size, '固定检查材料')
                            shutil.copy2(io_path(origin), io_path(target))
                        elif entry['kind'] == 'dir':
                            io_path(target).mkdir()
                        pinned.entries[key] = frozen
                pinned.verify_for_check()
                pinned.save()
            except BaseException:
                pinned.discard()
                raise
        return pinned

    def changed(self):
        self.generation += 1
        self.verified = None
        self.delivery_checks.clear()

    def save(self):
        self.record['generation'] = self.generation
        W.atomic_json(self.marker, self.record)
        self.marker_stamp = self._marker_stamp()

    def _marker_stamp(self):
        info = self.marker.stat()
        return info.st_ino, info.st_mtime_ns, info.st_size

    def refresh(self):
        stamp = self._marker_stamp()
        if stamp == self.marker_stamp:
            return
        updated = json.loads(self.marker.read_bytes())
        if any(updated[key] != self.record[key] for key in ('version', 'project', 'rootKey', 'stageKey', 'storeKey')):
            raise _conflict('暂存身份已变化')
        if updated['generation'] != self.generation:
            self.verified = self.verified_test = None
            self.delivery_checks.clear()
        self.record = updated
        self.entries = updated['entries']
        self.generation = updated['generation']
        self.latest_test = updated.get('latestTest')
        self.failed_checks = updated.get('failedChecks', {})
        self.marker_stamp = stamp

    @classmethod
    def load(cls, store, ident):
        if not re.fullmatch(r'[0-9a-f]{32}', ident):
            raise W.Problem('invalid_draft', '草稿编号无效')
        marker = store / (ident + '.json')
        _ordinary(marker.lstat())
        record = json.loads(marker.read_bytes())
        view = cls(store, marker, record)
        if (record['version'] != 1 or _key(store) != record['storeKey']
                or _key(view.directory) != record['stageKey']):
            raise _conflict('草稿目录已变化')
        return view

    def park(self):
        with self.lock:
            self.record.update(active=False, updated=time.time())
            self.save()

    def assign_owner(self, task):
        owner = W.RT.identity(os.getpid())
        if not owner or owner == 'unknown':
            raise W.Problem('owner_unknown', '不能核对当前运行的进程身份', 503)
        with self.lock:
            self.record.update(task=list(task), active=True, pid=os.getpid(), owner=owner)
            self.save()

    def check_checkout(self, current=None):
        if _key(self.project) != self.record['rootKey']:
            raise _conflict('项目目录已变化')
        if current is not None:
            saved = self.record['delivery']['checkout']
            branch = saved['branch']
            if (current['branch'] != branch or current['available'] != saved['available']
                    or branch == '(detached)' and current != saved):
                raise W.Problem('checkout_changed', '请切回这批改动所属的工作树和分支', 409)

    def ensure_backup(self, entry):
        if entry['before'] not in (None, 'directory'):
            path = self._data(entry, 'before')
            _ordinary(path.lstat())
            with path.open('r+b') as backup:
                if hashlib.file_digest(backup, 'sha256').hexdigest() != entry['before']:
                    raise _conflict('无法核实回滚文件 ' + entry['name'])
                os.fsync(backup.fileno())

    def _usable(self, write=False):
        self.guard()
        if self.record['phase'] != 'open':
            raise W.Problem('project_stage_closed', '本轮的暂存已关闭', 409)
        if write and self.readonly:
            raise PermissionError('项目当前只读')

    def normalize(self, name):
        name = _check_path(name)
        if self.path_guard(name, False):
            raise PermissionError('项目读取保护：' + name)
        return name

    @contextmanager
    def pinned(self, name):
        """Hold existing directory identities while resolving a lower entry."""
        with ExitStack() as stack:
            kernel = staging._kernel()
            _, info = stack.enter_context(staging._pin(kernel, self.project))
            if list(staging._identity(info)) != self.record['rootKey'] or resolve_path(self.project) != self.project:
                raise _conflict(str(self.project))
            parent = self.project
            for part in Path(name).parts[:-1]:
                parent /= part
                try:
                    stack.enter_context(staging._pin(kernel, parent))
                except FileNotFoundError:
                    break
            yield self.project / name

    def _data(self, entry, kind='upper'):
        return self.directory / (entry['id'] + '.' + kind)

    def _select(self, name, lower):
        parts = Path(name).parts
        for n in range(1, len(parts)):
            parent = self.entries.get(_entry_key('/'.join(parts[:n])))
            if parent and parent['kind'] != 'dir':
                raise FileNotFoundError(name)
        e = self.entries.get(_entry_key(name))
        if e:
            if e['kind'] == 'deleted':
                raise FileNotFoundError(name)
            return self._data(e)
        return lower

    @contextmanager
    def existing(self, name):
        # Pin the final entry too. This prevents a concurrent substitution by a junction.
        with self.pinned(name) as lower:
            path = self._select(name, lower)
            if self.parent and path == lower:
                with self.parent.existing(name) as entry:
                    yield entry
                return
            with staging._pin(staging._kernel(), path) as (_, info):
                _ordinary(info)
                yield path, info

    def info(self, name=''):
        with self.lock:
            self._usable()
            if not name:
                with self.pinned('') as root:
                    return io_path(root).stat()
            with self.existing(self.normalize(name)) as (_, info):
                return info

    def list(self, name=''):
        with self.lock:
            self._usable()
            name = self.normalize(name) if name else ''
            if not stat.S_ISDIR(self.info(name).st_mode):
                raise NotADirectoryError(name)
            names = {}
            if self.parent:
                try:
                    names = {_entry_key(n):n for n in self.parent.list(name)}
                except FileNotFoundError:
                    pass
            with self.pinned(name + '/_' if name else '_') as sentinel:
                folder = sentinel.parent
                native_folder = io_path(folder, tree=True)
                if self.parent is None and native_folder.is_dir():
                    for p in native_folder.iterdir():
                        try:
                            self.normalize(name + '/' + p.name if name else p.name)
                            _ordinary(p.lstat())
                        except (OSError, ValueError):
                            continue
                        names[_entry_key(p.name)] = p.name
            for e in self.entries.values():
                parent, _, leaf = e['name'].rpartition('/')
                if _entry_key(parent) == _entry_key(name):
                    if e['kind'] == 'deleted':
                        names.pop(_entry_key(leaf), None)
                    else:
                        names[_entry_key(leaf)] = leaf
            return list(names.values())

    def read(self, name, offset, count):
        if offset < 0 or count < 0:
            raise ValueError('invalid byte range')
        with self.lock:
            self._usable()
            with self.existing(self.normalize(name)) as (p, _), io_path(p).open('rb') as f:
                f.seek(offset)
                return f.read(count)

    def _capacity(self, entries, extra=0):
        if not self.record.get('delivery') and len(entries) > safe_executor.MAX_FILES:
            raise W.Problem('stage_capacity', '本轮修改文件数已达暂存上限', 413)
        file_publish.require_space(self.directory, extra, '暂存')

    def download_backup_bytes(self, name):
        with self.lock:
            if _entry_key(name) not in self.entries:
                try:
                    return self.info(name).st_size
                except FileNotFoundError:
                    pass
            return 0

    def download_space(self, total, received, backup):
        with self.lock:
            extra = total - received + backup
            if self.record['stageKey'][0] == self.record['rootKey'][0]:
                self._capacity(self.entries, extra + total)
            else:
                self._capacity(self.entries, extra)
                file_publish.require_space(self.project, total, '项目')

    def _entry(self, name, *, incoming=None):
        if self.path_guard(name, True):
            raise PermissionError('项目写入保护：' + name)
        key = _entry_key(name)
        if key in self.entries:
            return self.entries[key]
        parent = name.rpartition('/')[0]
        if not stat.S_ISDIR(self.info(parent).st_mode):
            raise NotADirectoryError(parent)
        e = dict(id=uuid.uuid4().hex, name=name, kind='deleted', before=None, size=0, beforeSize=0)
        self._capacity({**self.entries, key: e})
        try:
            with file_publish.storage_write('暂存'), self.pinned(name) as lower:
                try:
                    info = self.parent.info(name) if self.parent else io_path(lower).lstat()
                except FileNotFoundError:
                    info = None
                if info:
                    _ordinary(info)
                    if stat.S_ISDIR(info.st_mode):
                        if incoming is not None:
                            raise IsADirectoryError(name)
                        e.update(before='directory', kind='dir')
                        self._data(e).mkdir()
                    else:
                        # A completed incoming file is already the new copy. Preserve the old file once.
                        self._capacity(self.entries, info.st_size if incoming else 2 * info.st_size)
                        digest = hashlib.sha256()
                        with self.existing(name) as (p, _), io_path(p).open('rb') as src, self._data(e, 'before').open('xb') as dest:
                            remaining = info.st_size
                            while remaining:
                                block = src.read(min(file_publish.BLOCK, remaining))
                                if not block:
                                    raise _conflict(name)
                                file_publish.require_space(self.directory, len(block), '暂存')
                                dest.write(block)
                                digest.update(block)
                                remaining -= len(block)
                            if src.read(1):
                                raise _conflict(name)
                        if incoming is None:
                            shutil.copyfile(self._data(e, 'before'), self._data(e))
                        e.update(before=digest.hexdigest(), kind='file', size=info.st_size, beforeSize=info.st_size)
                if incoming is not None:
                    pending, previous, size, validate = incoming
                    if e['before'] != previous:
                        raise _conflict(name)
                    validate()
                    os.replace(pending, self._data(e))
                    e.update(kind='file', size=size)
        except BaseException:
            self._data(e, 'before').unlink(missing_ok=True)
            if e['kind'] == 'dir':
                if self._data(e).exists():
                    self._data(e).rmdir()
            else:
                self._data(e).unlink(missing_ok=True)
            raise
        self.entries[key] = e
        # The incoming candidate must invalidate the verified generation before any
        # fallible journal write. receive_file does both in this same locked section.
        if incoming is None:
            self.save()
        return e

    def _file(self, name, size):
        e = self._entry(self.normalize(name))
        if e['kind'] == 'dir' or e['before'] == 'directory':
            raise IsADirectoryError(name)
        self._capacity(self.entries, size - e['size'])
        p = self._data(e)
        if e['kind'] == 'deleted':
            p.write_bytes(b'')
        e.update(kind='file', size=size)
        self.changed()
        return p

    def write(self, name, offset, data):
        with self.lock:
            self._usable(True)
            if offset < 0:
                raise ValueError('invalid offset')
            e = self._entry(self.normalize(name))
            layout = e['kind'], e['size']
            with self._file(name, max(e['size'], offset + len(data))).open('r+b') as f:
                f.seek(offset)
                count = f.write(data)
            if self.record.get('delivery') and (e['kind'], e['size']) != layout:
                self.save()
            return count

    def replace(self, name, data):
        with self.lock:
            self._usable(True)
            self._file(name, len(data)).write_bytes(data)
            if self.record.get('delivery'):
                self.save()

    def resize(self, name, size):
        with self.lock:
            self._usable(True)
            with self._file(name, size).open('r+b') as f:
                f.truncate(size)
            if self.record.get('delivery'):
                self.save()

    def mkdir(self, name):
        with self.lock:
            self._usable(True)
            e = self._entry(self.normalize(name))
            if e['kind'] != 'deleted':
                raise FileExistsError(name)
            self._data(e).mkdir(exist_ok=True)
            e['kind'] = 'dir'
            self.changed()
            self.save()

    def remove(self, name):
        with self.lock:
            self._usable(True)
            e = self._entry(self.normalize(name))
            if e['kind'] == 'deleted':
                raise FileNotFoundError(name)
            if e['kind'] == 'dir' and self.list(name):
                raise OSError(39, '目录非空')
            p = self._data(e)
            p.rmdir() if e['kind'] == 'dir' else p.unlink()
            e.update(kind='deleted', size=0)
            self.changed()
            self.save()

    def _final(self, e):
        if e['kind'] == 'file':
            return _digest(self._data(e))
        return 'directory' if e['kind'] == 'dir' else None

    def edit(self, name, op, previous, data):
        """Keep one undo point per file and replace only a fully written candidate."""
        with self.lock:
            self._usable(True)
            key = _entry_key(self.normalize(name))
            entry = self._entry(name)
            expected = W.digest(previous) if previous is not None else None
            if self._final(entry) != expected:
                raise _conflict(name)
            # The journal already owns the original bytes. Later edits may need
            # their previous staged content until this tool operation is undone.
            undo = 'before' if previous is not None and expected == entry['before'] else previous
            prior = self.undo_edits.get(key)
            self.undo_edits[key] = op, W.digest(data), undo
            temporary = io_path(self._data(entry, 'pending'))
            try:
                self._capacity(self.entries, len(data))
                temporary.write_bytes(data)
                os.replace(temporary, io_path(self._data(entry)))
            except BaseException:
                if prior is None:
                    self.undo_edits.pop(key)
                else:
                    self.undo_edits[key] = prior
                raise
            finally:
                temporary.unlink(missing_ok=True)
            entry.update(kind='file', size=len(data))
            self.changed()
            self.save()

    def download_base(self, name):
        """Identify the approved target without creating any project or staging files."""
        with self.lock:
            self._usable(True)
            name = self.normalize(name)
            if self.path_guard(name, True):
                raise PermissionError('项目写入保护：' + name)
            parent = name.rpartition('/')[0]
            if not stat.S_ISDIR(self.info(parent).st_mode):
                raise NotADirectoryError(parent)
            try:
                with self.existing(name) as (path, info):
                    if not stat.S_ISREG(info.st_mode):
                        raise IsADirectoryError(name)
                    return _digest(path)
            except FileNotFoundError:
                return None

    def receive_file(self, name, previous, blocks, validate, expected_sha256=None):
        """Keep partial bytes outside the mounted view. Install a complete file atomically."""
        size = 0
        digest = hashlib.sha256()
        tmp = tempfile.NamedTemporaryFile(dir=self.directory, suffix='.incoming', delete=False)
        pending = Path(tmp.name)
        try:
            with file_publish.storage_write('暂存'), tmp as out:
                backup = self.download_backup_bytes(name)
                for block in blocks:
                    self.download_space(size + len(block), size, backup)
                    size += len(block)
                    out.write(block)
                    digest.update(block)
            revision = digest.hexdigest()
            if expected_sha256 and expected_sha256 != revision:
                raise W.Problem('download_checksum', '下载内容与指定 SHA-256 不符，未暂存', 409)
            with self.lock:
                validate()
                self._usable(True)
                name = self.normalize(name)
                entry = self.entries.get(_entry_key(name))
                if entry is None:
                    self._entry(name, incoming=(pending, previous, size, validate))
                else:
                    if self.path_guard(name, True):
                        raise PermissionError('项目写入保护：' + name)
                    if self._final(entry) != previous or entry['before'] == 'directory':
                        raise _conflict(name)
                    validate()
                    os.replace(pending, self._data(entry))
                    entry.update(kind='file', size=size)
                self.undo_edits.pop(_entry_key(name), None)
                self.changed()
                self.save()
            return size, revision
        finally:
            pending.unlink(missing_ok=True)

    def undo(self, op):
        with self.lock:
            self._usable(True)
            for key, (ident, expected, previous) in self.undo_edits.items():
                if op != ident:
                    continue
                e = self.entries[key]
                if self._final(e) != expected:
                    raise _conflict(e['name'])
                if previous is None:
                    self.remove(e['name'])
                else:
                    content = self._data(e, 'before').read_bytes() if previous == 'before' else previous
                    self.undo_edits.pop(key)
                    try:
                        self.replace(e['name'], content)
                    except BaseException:
                        self.undo_edits[key] = ident, expected, previous
                        raise
                self.undo_edits.pop(key, None)
                return dict(path=e['name'], staged=True, state='completed', revision=self._final(e),
                            restoresOperationId=op, projectRevision=self.revision())
        raise W.Problem('not_own_latest_write', '只可撤销本轮在该文件上的最后一次暂存编辑', 409)

    def changes(self):
        with self.lock:
            return {e['name']: e['kind'] for e in self.entries.values() if e['before'] != self._final(e)}

    def _current(self, path):
        try:
            with staging._pin(staging._kernel(), path) as (_, info):
                _ordinary(info)
                return 'directory' if stat.S_ISDIR(info.st_mode) else _digest(path)
        except FileNotFoundError:
            return None

    def _apply(self, e, before, after, data):
        with self.pinned(e['name']) as dst:
            if after == 'directory':
                io_path(dst).mkdir()
            elif before == 'directory':
                io_path(dst).rmdir()
            else:
                exclusive_file.write(dst, self.project, data.read_bytes() if after else None,
                                     before, safe_executor.MAX_BYTES)

    def _rollback(self):
        conflicts = []
        for key in reversed(self.record['applying']):
            e = self.entries[key]
            with self.pinned(e['name']) as dst:
                if 'fileSwap' in e:
                    try:
                        file_publish.settle(e, dst, rollback=True)
                    except (OSError, W.Problem):
                        conflicts.append(e['name'])
                    continue
                current = self._current(dst)
                if current == e['before']:
                    continue
                if current != e['after']:
                    conflicts.append(e['name'])
                    continue
                try:
                    self._apply(e, current, e['before'], self._data(e, 'before'))
                except (OSError, exclusive_file.Conflict):
                    conflicts.append(e['name'])
        if conflicts:
            raise _conflict(', '.join(conflicts))
        self.record.update(phase='open', applying=[])
        self.save()

    def publish(self, live, before=None, after=None, *, on_published=None):
        if self.parent or self.record.get('checkOnly'):
            raise W.Problem('disposable_check', '临时检查层只能丢弃', 409)
        with self.lock, W.writer_gate(W.local_writer_root(self.project), check=live):
            self._usable()
            if self.record.get('mounts') or self.record.get('backgroundShells'):
                raise W.Problem('project_unmount_busy', '本轮仍有活动命令，尚未写回', 409)
            live()
            changed = []
            for key, e in self.entries.items():
                e['after'] = self._final(e)
                if e['before'] == e['after']:
                    continue
                with self.pinned(e['name']) as dst:
                    if self._current(dst) != e['before']:
                        raise _conflict(e['name'])
                if self.record.get('delivery'):
                    self.ensure_backup(e)
                changed.append(key)
            changed.sort(key=lambda k: (0, k.count('/'), k) if self.entries[k]['after'] == 'directory'
                         else (2, -k.count('/'), k) if self.entries[k]['before'] == 'directory' else (1, 0, k))
            plan = [self.entries[k] for k in changed]
            # Replaced large files retain the original on the project volume until the whole
            # plan is durable. Account for every candidate before the first name is changed.
            required = sum(e['size'] if max(e['size'], e['beforeSize']) > W.LIMIT else
                           max(0, e['size'] - e['beforeSize']) for e in plan)
            file_publish.require_space(self.project, required, '项目')
            if plan and before:
                before(plan)
            self.record['phase'] = 'publishing'
            self.save()
            try:
                for key in changed:
                    live()
                    e = self.entries[key]
                    self.record['applying'].append(key)
                    self.save()  # Intent reaches disk before the checkout write.
                    if ('directory' not in (e['before'], e['after'])
                            and (os.name == 'posix' or max(e['size'], e['beforeSize']) > W.LIMIT)):
                        with self.pinned(e['name']) as dst:
                            with file_publish.storage_write('项目'):
                                file_publish.apply(self, e, dst, self._data(e), live)
                    else:
                        self._apply(e, e['before'], e['after'], self._data(e))
                live()
                if plan and after:
                    after(plan)
                live()
                self.record.update(phase='published', active=False, published=time.time(),
                                   publishedKeys=changed)
                self.save()
            except BaseException:
                self._rollback()
                raise
            try:
                if self.record.get('delivery') and plan:
                    self.finish_publication()
                else:
                    self.discard()
            except (OSError, W.Problem):
                # Publication is already durable. Recovery owns any leftover backups.
                if self.record['phase'] != 'published':
                    raise
            else:
                if plan and on_published:
                    on_published(plan)
            return [e['name'] for e in plan]

    def release_swaps(self):
        for entry in self.entries.values():
            if 'fileSwap' in entry:
                with self.pinned(entry['name']) as target:
                    file_publish.settle(entry, target, rollback=False)
                del entry['fileSwap']
                self.save()

    def finish_publication(self):
        """Keep the originals needed for rollback and release the staged candidates."""
        self.release_swaps()
        with staging._pin(staging._kernel(), self.directory) as (_, info):
            if list(staging._identity(info)) != self.record['stageKey']:
                raise _conflict('暂存目录')
            for entry in self.entries.values():
                path = self._data(entry)
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                _ordinary(info)
                if stat.S_ISDIR(info.st_mode):
                    path.rmdir()
                else:
                    path.unlink()

    def revert(self, live, path_guard):
        """Stage the inverse from verified originals, then use the same write journal."""
        live()
        self.check_checkout()
        if self.record['phase'] != 'published' or not self.record.get('publishedKeys'):
            raise W.Problem('rollback_unavailable', '这批改动没有可回滚版本', 409)
        inverse = View.create(self.store, self.project, self.record['task'],
                              delivery=dict(self.record['delivery'], reverts=self.marker.stem))
        inverse.guard, inverse.path_guard = live, path_guard
        try:
            for key in reversed(self.record['publishedKeys']):
                live()
                entry = self.entries[key]
                name, previous = entry['name'], entry['before']
                current = inverse._entry(name)
                if current['before'] != entry['after']:
                    raise _conflict(name)
                if previous is None:
                    inverse.remove(name)
                elif previous == 'directory':
                    inverse.mkdir(name)
                else:
                    self.ensure_backup(entry)
                    inverse._capacity(inverse.entries, entry['beforeSize'] - current['size'])
                    target = inverse._file(name, entry['beforeSize'])
                    with self._data(entry, 'before').open('rb') as src, target.open('wb') as dst:
                        while block := src.read(file_publish.BLOCK):
                            live()
                            dst.write(block)
                inverse.save()
            paths = inverse.publish(live)
            return inverse.marker.stem, paths
        except BaseException:
            if inverse.record['phase'] == 'open':
                inverse.discard()
            raise

    def discard(self):
        with self.lock:
            if self.record['phase'] == 'publishing':
                raise _conflict('需先核对中断的写回')
            if self.record.get('mounts') or self.record.get('backgroundShells'):
                raise _conflict('暂存卷仍被进程持有')
            if self.record['phase'] == 'published':
                self.release_swaps()
            with staging._pin(staging._kernel(), self.store) as (_, info):
                if list(staging._identity(info)) != self.record['storeKey'] or self.store.resolve() != self.store:
                    raise _conflict('暂存目录')
                try:
                    staging._remove_entry(staging._kernel(), self.directory, tuple(self.record['stageKey']))
                except FileNotFoundError:
                    pass
                self.marker.unlink(missing_ok=True)
            self.record['phase'] = 'closed'


class PinnedCheckView(View):
    def verify_for_check(self):
        # Per-file staging writes are outside the checkout. A notification on
        # the original checkout makes its live lower files unsafe to certify.
        try:
            generation = directory_generation.generation(self.project)
        except (OSError, ValueError):
            generation = None
        if generation != self.source_generation:
            raise W.Problem('check_source_changed', '检查的原目录已变化，无法确认被测版本', 409)

    @contextmanager
    def _checking_source(self):
        self.verify_for_check()
        try:
            yield
        except FileNotFoundError:
            self.verify_for_check()
            raise
        else:
            self.verify_for_check()

    @contextmanager
    def existing(self, name):
        with self._checking_source(), super().existing(name) as entry:
            yield entry

    def info(self, name=''):
        if name:
            return super().info(name)
        with self._checking_source():
            return super().info(name)

    def list(self, name=''):
        with self._checking_source():
            return super().list(name)


def recover(store, *, ident=None):
    store = Path(store).absolute()
    if not store.is_dir() or store.resolve() != store:
        return []
    reclaimed = []
    markers = store.glob('*.json') if ident is None else (store / (ident + '.json'),)
    with FileLock(store / 'registry.lock'):
        for marker in markers:
            if not re.fullmatch(r'[0-9a-f]{32}', marker.stem):
                continue
            try:
                _ordinary(marker.lstat())
                record = json.loads(marker.read_bytes())
                if (record.get('version') != 1 or record.get('storeKey') != _key(store)
                        or not staging._key(record.get('stageKey')) or not staging._key(record.get('rootKey'))
                        or type(record.get('pid')) is not int or not str(record.get('owner', '')).isdigit()
                        or W.RT.identity(record['pid']) in (record['owner'], 'unknown')):
                    continue
                if any(W.RT.identity(job['pid']) in (job['identity'], 'unknown')
                       for job in record.get('backgroundShells', {}).values()):
                    continue
                view = View(store, marker, record)
                if record.pop('backgroundShells', None):
                    view.changed()
                    view.save()
                if record.get('mounts'):
                    from .project_mount import detach
                    for mount in record['mounts']:
                        detach(mount)
                    record['mounts'] = []
                    view.save()
                if record['phase'] in ('publishing', 'published'):
                    if _key(view.directory) != record['stageKey'] or _key(view.project) != record['rootKey']:
                        continue
                    if not isinstance(view.entries, dict) or not all(
                        isinstance(e, dict) and key == _entry_key(_check_path(e['name']))
                        and re.fullmatch(r'[0-9a-f]{32}', e['id']) and file_publish.valid_journal(e.get('fileSwap', {}))
                        and all(v in (None, 'directory') or isinstance(v, str) and re.fullmatch(r'[0-9a-f]{64}', v)
                                for v in (e.get('before'), e.get('after')))
                        for key,e in view.entries.items()
                    ):
                        continue
                    if record['phase'] == 'publishing':
                        with FileLock(W.writer_lock_path(view.project)):
                            view._rollback()
                elif record['phase'] not in ('open', 'published'):
                    continue
                delivery = record.get('delivery')
                if delivery and (record['phase'] == 'published' or view.entries and not delivery.get('reverts')):
                    if record['phase'] == 'published':
                        view.finish_publication()
                    elif record.get('active'):
                        # A writer may have updated bytes immediately before it
                        # crashed. Preserve them without reusing its test claim.
                        view.changed()
                    view.park()
                    continue
                view.discard()
                reclaimed.append(marker.stem)
            except (OSError, ValueError, TypeError, KeyError, W.Problem):
                continue
    return reclaimed
