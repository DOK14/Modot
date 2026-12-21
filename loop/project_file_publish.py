"""Stream a verified checkout change onto its destination volume; journal the reversible name changes."""
import ctypes
from ctypes import wintypes
from contextlib import contextmanager, ExitStack
import errno
import hashlib
import os
import re
import shutil
import stat
import time

from . import exclusive_file, repository_staging as staging, workbench as W
from .prepared_sources import DISK_RESERVE_BYTES
from .windows_paths import io_path

BLOCK = 1024 * 1024


def available(directory):
    return max(0, shutil.disk_usage(io_path(directory)).free - DISK_RESERVE_BYTES)


def require_space(directory, additional, label):
    if additional <= 0:
        return
    free = available(directory)
    if additional > free:
        raise W.Problem('stage_capacity', f'{label}磁盘需要再写 {additional:,} 字节，可用 {free:,} 字节'
                        f'（已预留 {DISK_RESERVE_BYTES // 1048576} MiB）。', 413)


@contextmanager
def storage_write(label):
    try:
        yield
    except OSError as error:
        if error.errno == errno.ENOSPC or getattr(error, 'winerror', None) in (39, 112):
            raise W.Problem('stage_capacity', f'{label}磁盘在分块写入期间空间不足。', 413) from error
        raise


def _conflict(path):
    return W.Problem('revision_conflict', '文件身份或内容已变化，已保留可恢复的版本：' + path.name, 409)


@contextmanager
def _owned(path, *, create=False, share_delete=False):
    """Hold the same regular file for hashing, rename and disposal."""
    kernel = staging._kernel()
    access = 0x80010000 | (0x40000000 if create else 0)  # GENERIC_READ | DELETE [+ GENERIC_WRITE]
    deadline = time.monotonic() + 1
    while True:
        handle = kernel.CreateFileW(staging._native(path), access, 5 if share_delete else 0, None,
                                    1 if create else 3, 0x00200000, None)
        if handle not in (None, ctypes.c_void_p(-1).value):
            break
        err = ctypes.get_last_error()
        if err not in (32, 33) or time.monotonic() >= deadline:
            raise ctypes.WinError(err)
        time.sleep(.02)
    with exclusive_file._open_stream(handle, kernel) as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise _conflict(path)
        yield stream, [info.st_dev, info.st_ino], kernel, handle


def _rename(opened, target):
    # FILE_RENAME_INFO with ReplaceIfExists=FALSE. A competing new entry always wins.
    class RenameInfo(ctypes.Structure):
        _fields_ = [('flags', wintypes.DWORD), ('root', wintypes.HANDLE),
                    ('length', wintypes.DWORD), ('name', wintypes.WCHAR * 1)]

    name = str(target).encode('utf-16-le')
    buffer = ctypes.create_string_buffer(max(ctypes.sizeof(RenameInfo),
                                             RenameInfo.name.offset + len(name) + ctypes.sizeof(wintypes.WCHAR)))
    info = RenameInfo.from_buffer(buffer)
    info.length = len(name)
    ctypes.memmove(ctypes.addressof(buffer) + RenameInfo.name.offset, name, len(name))
    _, _, kernel, handle = opened
    if not kernel.SetFileInformationByHandle(handle, 3, buffer, ctypes.sizeof(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())


def _delete(opened):
    _, _, kernel, handle = opened
    flag = ctypes.c_ubyte(1)
    if not kernel.SetFileInformationByHandle(handle, 4, ctypes.byref(flag), ctypes.sizeof(flag)):
        raise ctypes.WinError(ctypes.get_last_error())


def _replace(target, temp, backup):
    # Windows keeps the old file in backup and transfers its ACL and streams.
    function = staging._kernel().ReplaceFileW
    function.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
                         wintypes.DWORD, wintypes.LPVOID, wintypes.LPVOID]
    function.restype = wintypes.BOOL
    if not function(staging._native(target), staging._native(temp), staging._native(backup), 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def _digest(stream):
    stream.seek(0)
    return hashlib.file_digest(stream, 'sha256').hexdigest()


def _checked(opened, path, key, digest=None):
    if key != opened[1] or digest is not None and _digest(opened[0]) != digest:
        raise _conflict(path)


def _names(entry, target):
    stem = '.modot-record-' + entry['id']
    return target.with_name(stem + '.new'), target.with_name(stem + '.old')


def valid_journal(value):
    if not isinstance(value, dict):
        return False
    for field in ('newKey', 'oldKey', 'displacedKey'):
        if field in value:
            key = value[field]
            if not (isinstance(key, list) and len(key) == 2 and
                    all(type(part) is int and part >= 0 for part in key) and key[1] > 0):
                return False
    if 'displacedKey' in value or 'displacedHash' in value:
        return ('oldKey' in value and 'displacedKey' in value and
                isinstance(value.get('displacedHash'), str) and
                re.fullmatch(r'[0-9a-f]{64}', value['displacedHash']) is not None)
    return True


def apply(view, entry, target, data, live):
    if os.name == 'posix':
        from .posix_publish import install
        return install(view, entry, target, data, live)
    temp, backup = _names(entry, target)
    if os.path.lexists(io_path(temp)) or os.path.lexists(io_path(backup)):
        raise _conflict(target)
    swap = entry['fileSwap'] = {}
    view.save()
    with ExitStack() as stack:
        candidate = None
        candidate_handles = stack.enter_context(ExitStack())
        if entry['after'] is not None:
            require_space(target.parent, data.stat().st_size, '项目')
            candidate = candidate_handles.enter_context(_owned(temp, create=True))
            swap['newKey'] = candidate[1]
            view.save()
            checked = 0.0
            with data.open('rb') as source:
                while block := source.read(BLOCK):
                    now = time.monotonic()
                    if now - checked >= .2:
                        live()
                        checked = now
                    require_space(target.parent, len(block), '项目')
                    remainder = memoryview(block)
                    while remainder:
                        count = candidate[0].write(remainder)
                        if not count:
                            raise OSError('项目盘分块写入中断')
                        remainder = remainder[count:]
            live()
            os.fsync(candidate[0].fileno())
            if _digest(candidate[0]) != entry['after']:
                raise _conflict(temp)
        live()
        if entry['before'] is not None:
            original = stack.enter_context(_owned(target, share_delete=candidate is not None))
            if _digest(original[0]) != entry['before']:
                raise _conflict(target)
            swap['oldKey'] = original[1]
            view.save()
            live()
            if candidate is None:
                _rename(original, backup)
            else:
                candidate_handles.close()
                if os.path.lexists(io_path(backup)):
                    raise _conflict(backup)
                _replace(target, temp, backup)
                observed = io_path(backup).lstat()
                if [observed.st_dev, observed.st_ino] != original[1]:
                    # A concurrent rename won during the native name replacement.
                    # Restore those exact displaced bytes during rollback.
                    with _owned(backup) as displaced:
                        swap['displacedKey'] = displaced[1]
                        swap['displacedHash'] = _digest(displaced[0])
                    view.save()
                    raise _conflict(target)
        elif candidate is not None:
            _rename(candidate, target)
    if entry['after'] is not None:
        info = io_path(target).lstat()
        if [info.st_dev, info.st_ino] != swap['newKey']:
            raise _conflict(target)


def _remove_owned(path, key, digest=None):
    if not key:
        return
    try:
        with _owned(path) as opened:
            _checked(opened, path, key, digest)
            _delete(opened)
    except FileNotFoundError:
        pass


def settle(entry, target, *, rollback):
    """An interrupted copy, a completed swap and an external replacement have distinct identities."""
    if os.name == 'posix':
        from .posix_publish import finish
        return finish(entry, target, rollback)
    swap = entry['fileSwap']
    temp, backup = _names(entry, target)
    if rollback:
        with ExitStack() as stack:
            original = None
            if swap.get('oldKey') and os.path.lexists(io_path(backup)):
                original = stack.enter_context(_owned(backup))
                _checked(original, backup, swap.get('displacedKey', swap['oldKey']),
                         swap.get('displacedHash', entry['before']))
            if swap.get('newKey') and os.path.lexists(io_path(target)):
                with _owned(target) as installed:
                    if installed[1] == swap['newKey']:
                        _checked(installed, target, swap['newKey'], entry['after'])
                        if original is not None:
                            _rename(installed, temp)
                        elif entry['before'] is None:
                            _delete(installed)
                        else:
                            raise _conflict(target)
                    elif original is not None:
                        raise _conflict(target)
            if original is not None:
                if entry['after'] is not None:
                    # The new file is back under its own name on disk. If both names
                    # vanished, respect the later deletion and retain the backup.
                    if not os.path.lexists(io_path(temp)):
                        raise _conflict(target)
                    with _owned(temp) as pending:
                        _checked(pending, temp, swap.get('newKey'))
                _rename(original, target)
    else:
        _remove_owned(backup, swap.get('oldKey'), entry['before'])
    _remove_owned(temp, swap.get('newKey'))
