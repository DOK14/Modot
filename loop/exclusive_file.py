"""Windows exclusive exact-byte writes. Callers retain a durable pre-write backup.

This is deliberately not rename-based: a share-zero handle prevents another
editor from opening/replacing the file between the version check and the write.
A crash can leave a partial file; callers must retain unknown and the backup.
CreateFile sharing: https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-createfilew
"""

# 主要引用方包括 `workbench.py` 和 `integrations.py`。

import ctypes
from ctypes import wintypes as T
import errno
import hashlib
import os
from pathlib import Path
import stat
import time
import uuid

from .windows_paths import resolve_path


class Conflict(ValueError):
    # 把稳定的错误码和细节交给上层转换成可核对的写入冲突。
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


# 打开已取得的 Windows 文件句柄，不再次按文件名解析路径。
def _open_stream(handle, kernel):
    import msvcrt

    try:
        fd = msvcrt.open_osfhandle(handle, os.O_BINARY | os.O_RDWR)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, "r+b", buffering=0)
    except BaseException:
        os.close(fd)
        raise


def _posix_observe(path, expected, limit):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
            raise Conflict("linked_file", "符号链接、重解析点或硬链接文件不支持原位恢复") from exc
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Conflict("linked_file", "符号链接、重解析点或硬链接文件不支持原位恢复")
        if info.st_size > limit:
            raise Conflict("large_file", "当前文件超过受控恢复上限")
        try:
            linfo = path.lstat()
        except FileNotFoundError as exc:
            raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入") from exc
        if not os.path.samestat(info, linfo):
            raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise Conflict("large_file", "当前文件超过受控恢复上限")
        if expected is not None and hashlib.sha256(data).hexdigest() != expected:
            raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入")
        return (info.st_dev, info.st_ino), info.st_mode & 0o777


def _posix_checked_target(path, root, expected):
    raw_root = Path(root).absolute()
    resolved_root = resolve_path(root)
    candidate = Path(path).absolute()
    if candidate.is_relative_to(raw_root):
        rel = candidate.relative_to(raw_root)
    elif candidate.is_relative_to(resolved_root):
        rel = candidate.relative_to(resolved_root)
    else:
        raise Conflict("path_escape", "已打开文件的目标路径已经变化")
    if not rel.parts:
        raise Conflict("path_escape", "已打开文件的目标路径已经变化")
    cursor = resolved_root
    for idx, part in enumerate(rel.parts):
        cursor = cursor / part
        is_last = idx == len(rel.parts) - 1
        try:
            info = cursor.lstat()
        except FileNotFoundError as exc:
            if is_last and expected is None:
                continue
            raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入") from exc
        if stat.S_ISLNK(info.st_mode):
            raise Conflict("linked_file", "符号链接、重解析点或硬链接文件不支持原位恢复")
        if not is_last and not stat.S_ISDIR(info.st_mode):
            raise Conflict("path_escape", "已打开文件的目标路径已经变化")
    target = resolved_root / rel
    try:
        parent = target.parent.resolve(strict=True)
    except OSError as exc:
        raise Conflict("path_escape", "已打开文件的目标路径已经变化") from exc
    if parent != (resolved_root / rel.parent):
        raise Conflict("path_escape", "已打开文件的目标路径已经变化")
    return target


def _write_posix(path, root, raw, expected, limit):
    from . import posix_publish

    target = _posix_checked_target(path, root, expected)
    after_digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
    old_key = None
    old_mode = None
    if expected is not None:
        observed = _posix_observe(target, expected, limit)
        if observed is None:
            raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入")
        old_key, old_mode = observed
    elif os.path.lexists(target):
        raise Conflict("revision_conflict", "目标文件已存在，未覆盖")

    tmp = target.parent / f".modot-cas-{uuid.uuid4().hex[:12]}.tmp"
    unsupported = {
        errno.ENOTSUP,
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
        errno.EINVAL,
        getattr(errno, "ENOSYS", errno.EINVAL),
        errno.EXDEV,
    }
    try:
        if raw is None:
            try:
                posix_publish._rename(target, tmp, exchange=False)
            except OSError as exc:
                if exc.errno in unsupported:
                    raise Conflict("unsupported_platform", "当前文件系统不支持原子交换写入") from exc
                if exc.errno == errno.ENOENT:
                    raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入") from exc
                raise
            try:
                displaced = _posix_observe(tmp, expected, limit)
                if displaced is None or displaced[0] != old_key:
                    raise Conflict("revision_conflict", "删除期间检测到外部编辑，已恢复")
            except (Conflict, OSError):
                try:
                    posix_publish._rename(tmp, target, exchange=False)
                except OSError:
                    pass
                raise
            return None

        with tmp.open("xb") as output:
            output.write(raw)
            if old_mode is not None:
                os.fchmod(output.fileno(), old_mode)
            output.flush()
            os.fsync(output.fileno())
        new_observed = _posix_observe(tmp, after_digest, limit)
        new_key = new_observed[0] if new_observed else None

        if expected is not None:
            again = _posix_observe(target, expected, limit)
            if again is None or again[0] != old_key:
                raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入")
        try:
            posix_publish._rename(tmp, target, exchange=expected is not None)
        except OSError as exc:
            if exc.errno in unsupported:
                raise Conflict("unsupported_platform", "当前文件系统不支持原子交换写入") from exc
            if exc.errno == errno.EEXIST and expected is None:
                raise Conflict("revision_conflict", "目标文件已存在，未覆盖") from exc
            if exc.errno == errno.ENOENT and expected is not None:
                raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入") from exc
            raise
        if expected is not None:
            try:
                displaced = _posix_observe(tmp, expected, limit)
                if displaced is None or displaced[0] != old_key:
                    raise Conflict("revision_conflict", "写入期间检测到外部编辑，已回退")
            except (Conflict, OSError):
                try:
                    live = _posix_observe(target, after_digest, limit)
                    if live is not None and live[0] == new_key:
                        posix_publish._rename(tmp, target, exchange=True)
                except (Conflict, OSError):
                    pass
                raise
        return raw
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# 调用方提供原版本与受控根目录。
# `raw is None` 表示删除且必须有明确原版本。
# 写入和删除都在独占句柄或原子交换上核对身份。
def write(path, root, raw, expected, limit):
    if raw is not None and (not isinstance(raw, bytes) or len(raw) > limit):
        raise Conflict("large_file", "独占写入内容无效或超出上限")
    if raw is None and expected is None:
        raise Conflict("revision_conflict", "删除需要已有文件的明确版本")
    if os.name == "posix":
        return _write_posix(path, root, raw, expected, limit)
    if os.name != "nt":
        raise Conflict("unsupported_platform", "当前平台不支持受控原子文件写入")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        T.LPCWSTR,
        T.DWORD,
        T.DWORD,
        T.LPVOID,
        T.DWORD,
        T.DWORD,
        T.HANDLE,
    ]
    kernel.CreateFileW.restype = T.HANDLE
    kernel.CloseHandle.argtypes = [T.HANDLE]
    kernel.CloseHandle.restype = T.BOOL

    class Info(ctypes.Structure):
        _fields_ = [
            ("attributes", T.DWORD),
            ("created", T.FILETIME),
            ("accessed", T.FILETIME),
            ("written", T.FILETIME),
            ("volume", T.DWORD),
            ("sizeHigh", T.DWORD),
            ("sizeLow", T.DWORD),
            ("links", T.DWORD),
            ("indexHigh", T.DWORD),
            ("indexLow", T.DWORD),
        ]

    kernel.GetFileInformationByHandle.argtypes = [T.HANDLE, ctypes.POINTER(Info)]
    kernel.GetFileInformationByHandle.restype = T.BOOL
    kernel.GetFinalPathNameByHandleW.argtypes = [T.HANDLE, T.LPWSTR, T.DWORD, T.DWORD]
    kernel.GetFinalPathNameByHandleW.restype = T.DWORD
    path = Path(path).absolute()
    root = resolve_path(root)
    name = str(path)
    native = (
        ("\\\\?\\UNC\\" + name[2:]) if name.startswith("\\\\") else "\\\\?\\" + name
    )
    deadline = time.monotonic() + 1
    while True:
        handle = kernel.CreateFileW(
            native,
            0xC0000000 | (0x10000 if raw is None else 0),
            0,
            None,
            1 if expected is None else 3,
            0x00200000,
            None,
        )
        if handle not in (None, ctypes.c_void_p(-1).value):
            break
        error = ctypes.get_last_error()
        if error not in (5, 32, 33) or time.monotonic() >= deadline:
            raise Conflict(
                "file_busy", "无法独占打开当前文件，未写入；请等待外部编辑器释放文件"
            )
        time.sleep(0.02)
    try:
        info = Info()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & 0x400 or info.links != 1:
            raise Conflict(
                "linked_file", "符号链接、重解析点或硬链接文件不支持原位恢复"
            )
        if (info.sizeHigh << 32 | info.sizeLow) > limit:
            raise Conflict("large_file", "当前文件超过受控恢复上限")
        buffer = ctypes.create_unicode_buffer(32768)
        length = kernel.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
        if not length or length >= len(buffer):
            raise Conflict("path_escape", "无法核对已打开文件的实际路径")
        final = buffer.value
        final = (
            "\\\\" + final[8:]
            if final.startswith("\\\\?\\UNC\\")
            else final[4:]
            if final.startswith("\\\\?\\")
            else final
        )
        actual = Path(final)
        if os.path.normcase(str(actual)) != os.path.normcase(
            str(path)
        ) or not actual.is_relative_to(root):
            raise Conflict("path_escape", "已打开文件的目标路径已经变化")
        owned = handle
        handle = None
        stream = _open_stream(owned, kernel)
        with stream:
            before = stream.read(limit + 1)
            if (
                before != b""
                if expected is None
                else hashlib.sha256(before).hexdigest() != expected
            ):
                raise Conflict("revision_conflict", "独占打开后发现外部编辑，未写入")
            if raw is None:
                import msvcrt

                kernel.SetFileInformationByHandle.argtypes = [
                    T.HANDLE,
                    ctypes.c_int,
                    T.LPVOID,
                    T.DWORD,
                ]
                kernel.SetFileInformationByHandle.restype = T.BOOL
                remove = ctypes.c_ubyte(1)
                if not kernel.SetFileInformationByHandle(
                    msvcrt.get_osfhandle(stream.fileno()),
                    4,
                    ctypes.byref(remove),
                    ctypes.sizeof(remove),
                ):
                    raise ctypes.WinError(ctypes.get_last_error())
                return None
            stream.seek(0)
            remaining = memoryview(raw)
            while remaining:
                count = stream.write(remaining)
                if not count:
                    raise OSError("文件写入中断，需核对保留备份")
                remaining = remaining[count:]
            stream.truncate(len(raw))
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            observed = stream.read(limit + 1)
            if observed != raw:
                raise OSError("独占写入后字节核验失败，需核对保留备份")
            return observed
    finally:
        if handle is not None:
            kernel.CloseHandle(handle)
