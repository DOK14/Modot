"""Atomic POSIX publication for project_transaction's existing fileSwap journal."""
import ctypes
import hashlib
import os
from pathlib import Path
import stat
import sys

from .project_file_publish import BLOCK, _conflict, _names, require_space
from .workbench import Problem


def _rename(source, target, *, exchange=False):
    # Never fall back to a blind overwrite if the filesystem lacks exchange.
    lib = ctypes.CDLL(None, use_errno=True)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW
    src = os.open(source.parent, flags)
    try:
        dst = os.open(target.parent, flags)
        try:
            fn = lib.renameatx_np if sys.platform == 'darwin' else lib.renameat2
            fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            fn.restype = ctypes.c_int
            exclusive = 4 if sys.platform == 'darwin' else 1
            if fn(src, os.fsencode(source.name), dst, os.fsencode(target.name), 2 if exchange else exclusive):
                code = ctypes.get_errno()
                raise OSError(code, os.strerror(code), str(target))
        finally:
            os.close(dst)
    finally:
        os.close(src)


def _pending(entry, target):
    candidate, backup = _names(entry, target)
    if entry['after'] is not None:
        return candidate
    # A deleted file's parent may itself be removed in this transaction.
    # Keep the reversible name at the checkout root until settlement.
    root = target.parents[len(Path(entry['name']).parts) - 1]
    return root / backup.name


def _identity(info):
    return [info.st_dev, info.st_ino]


def _observe(path, digest=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or digest is not None and hashlib.file_digest(stream, 'sha256').hexdigest() != digest
                or not os.path.samestat(info, path.lstat())):
            raise _conflict(path)
        return _identity(info)


def install(view, entry, target, data, live):
    pending = _pending(entry, target)
    if os.path.lexists(pending):
        raise _conflict(pending)
    before, after = entry['before'], entry['after']
    swap = entry['fileSwap'] = {}
    if before is not None:
        old = _observe(target, before)
        if not old:
            raise _conflict(target)
        swap['oldKey'] = old
    view.save()
    if after is not None:
        with data.open('rb') as source, pending.open('xb') as output:
            swap['newKey'] = _identity(os.fstat(output.fileno()))
            view.save()
            while block := source.read(BLOCK):
                live()
                require_space(target.parent, len(block), '项目')
                output.write(block)
            if before is not None:
                os.fchmod(output.fileno(), target.lstat().st_mode & 0o777)
            output.flush()
            os.fsync(output.fileno())
        if _observe(pending, after) != swap['newKey']:
            raise _conflict(pending)
    live()
    if before is not None and _observe(target, before) != swap['oldKey']:
        raise _conflict(target)
    if after is None:
        _rename(target, pending)
    else:
        _rename(pending, target, exchange=before is not None)
    # Exchange leaves the exact displaced file at the journalled temporary name.
    if before is not None:
        try:
            if _observe(pending, before) != swap['oldKey']:
                raise _conflict(target)
        except (OSError, Problem):
            if _observe(target, after) == swap.get('newKey'):
                _rename(pending, target, exchange=after is not None)
            raise
    if after is not None and _observe(target, after) != swap['newKey']:
        raise _conflict(target)


def finish(entry, target, rollback):
    pending = _pending(entry, target)
    swap = entry['fileSwap']
    old, new = swap.get('oldKey'), swap.get('newKey')
    held = _observe(pending)
    if rollback:
        current = _observe(target)
        if old and held == old:
            if _observe(pending, entry['before']) != old or _observe(target, entry['after']) != new:
                raise _conflict(target)
            _rename(pending, target, exchange=new is not None)
            held = new
        elif not old and new and current == new:
            if _observe(target, entry['after']) != new:
                raise _conflict(target)
            _rename(target, pending)
            held = new
        elif old and current == new:
            raise _conflict(target)
        elif old and not new and current is None:
            raise _conflict(target)
    if held:
        expected = new if rollback else old
        if held != expected or _observe(pending, None if rollback else entry['before']) != expected:
            raise _conflict(pending)
        pending.unlink()
