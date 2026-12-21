"""Command-scoped FUSE projection of the existing transactional project view."""
import errno
from functools import wraps
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time

from . import workbench as W
from .project_mount import CommandScratch
from .project_transaction import _key


def _operation(method):
    @wraps(method)
    def invoke(*args):
        try:
            return method(*args)
        except W.Problem as error:
            raise OSError(errno.ENOSPC if error.code == "stage_capacity" else errno.EACCES, error.message) from error
        except OSError as error:
            if error.errno:
                raise
            code = {FileNotFoundError: errno.ENOENT, FileExistsError: errno.EEXIST,
                    IsADirectoryError: errno.EISDIR, NotADirectoryError: errno.ENOTDIR}.get(type(error), errno.EACCES)
            raise OSError(code, str(error)) from error
    return invoke


def detach(record):
    path = Path(record["path"])
    if not os.path.ismount(path):
        return
    if (_key(path.parent) != record["parentKey"] or path.name != "workspace"
            or not path.parent.name.startswith("harness-task-")):
        raise W.Problem("project_unmount_busy", "挂载点身份已变化", 409)
    argv = ["/sbin/umount", str(path)] if sys.platform == "darwin" else ["/usr/bin/fusermount3", "-u", str(path)]
    result = subprocess.run(argv, capture_output=True, timeout=10)
    if result.returncode or os.path.ismount(path):
        raise W.Problem("project_unmount_busy", "隔离项目卷仍在使用，未清理", 409)


class Mount:
    use_ns = True

    def __init__(self, view, target, readonly, excluded):
        try:
            from mfusepy import FUSE
        except (ImportError, OSError, RuntimeError) as error:
            driver = "macFUSE" if sys.platform == "darwin" else "Linux FUSE"
            raise W.Problem("project_fuse_missing", f"沙箱草稿挂载需要 {driver} 和 mfusepy，未运行命令", 503) from error
        from .project_work import output_directory
        self.view, self.target = view, target
        self.readonly, self.excluded = readonly, excluded
        self.ready = threading.Event()
        self.error = None
        self.attachment = dict(path=str(target), parentKey=_key(target.parent))
        if command := getattr(view, "shell_operation", None):
            self.attachment["operationId"] = command
        self.material = CommandScratch(view.directory)
        self.material.output = output_directory(view)
        self.output_name = ".modot-output-" + self.material.output.name if self.material.output else None

        def serve():
            try:
                FUSE(self, str(target), foreground=True, nothreads=True, fsname="Modot",
                     attr_timeout=0, entry_timeout=0, negative_timeout=0)
            except BaseException as error:
                self.error = error
            finally:
                self.ready.set()

        self.thread = threading.Thread(target=serve, name="project-fuse", daemon=True)
        self.thread.start()

    def init(self, path):
        self.ready.set()

    def wait_ready(self, validate):
        if not self.ready.wait(30) or self.error or not self.thread.is_alive() or not os.path.ismount(self.target):
            raise W.Problem("project_mount_unavailable", f"无法挂载沙箱草稿，请检查 FUSE 服务：{self.error or '未就绪'}", 503)
        validate()
        with self.view.lock:
            self.view.record.setdefault("mounts", []).append(self.attachment)
            self.view.save()

    def close(self):
        detach(self.attachment)
        self.thread.join(10)
        if self.thread.is_alive():
            raise W.Problem("project_unmount_busy", "草稿挂载服务仍在运行", 409)
        self.material.discard()
        with self.view.lock:
            mounts = self.view.record.get("mounts", [])
            if self.attachment in mounts:
                mounts.remove(self.attachment)
                self.view.save()

    def _map(self, path, write=False):
        name = path.removeprefix("/")
        first, slash, tail = name.partition("/")
        if first in self.excluded:
            raise FileNotFoundError(name)
        if first == ".harness-check" or first == self.output_name:
            self.view._usable()
            return self.material, ("material" if first == ".harness-check" else "output") + slash + tail
        if write and self.readonly:
            raise OSError(errno.EROFS, name)
        self.view._usable(write)
        return self.view, name

    @_operation
    def getattr(self, path, fh=None):
        storage, name = self._map(path)
        info = storage.info(name)
        return dict(st_mode=info.st_mode, st_nlink=info.st_nlink, st_size=info.st_size,
                    st_uid=os.getuid(), st_gid=os.getgid(), st_atime=info.st_atime_ns,
                    st_ctime=info.st_ctime_ns, st_mtime=info.st_mtime_ns)

    @_operation
    def readdir(self, path, fh):
        storage, name = self._map(path)
        values = storage.list(name)
        if path == "/":
            values = [item for item in values if item not in self.excluded]
            if self.material.path("material").is_dir():
                values.append(".harness-check")
            if self.output_name:
                values.append(self.output_name)
        return [".", "..", *values]

    @_operation
    def open(self, path, flags):
        storage, name = self._map(path, bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_TRUNC)))
        storage.info(name)
        if flags & os.O_TRUNC:
            storage.resize(name, 0)
        return 0

    @_operation
    def create(self, path, mode, fi=None):
        storage, name = self._map(path, True)
        storage.replace(name, b"")
        return 0

    @_operation
    def read(self, path, size, offset, fh):
        storage, name = self._map(path)
        return storage.read(name, offset, size)

    @_operation
    def write(self, path, data, offset, fh):
        storage, name = self._map(path, True)
        return storage.write(name, offset, data)

    @_operation
    def flush(self, path, fh):
        with self.view.lock:
            self.view._usable()
            if self.view.record.get("delivery"):
                self.view.save()

    @_operation
    def fsync(self, path, datasync, fh):
        storage, name = self._map(path)
        if storage is self.material:
            with storage.path(name).open("rb") as stream:
                os.fsync(stream.fileno())
        else:
            with self.view.lock, self.view.existing(self.view.normalize(name)) as (file, _):
                with file.open("rb") as stream:
                    os.fsync(stream.fileno())
        return self.flush(path, fh)

    @_operation
    def truncate(self, path, length, fh=None):
        storage, name = self._map(path, True)
        storage.resize(name, length)

    @_operation
    def chmod(self, path, mode):
        storage, name = self._map(path, True)
        info = storage.info(name)
        keep = 0o700 if stat.S_ISDIR(info.st_mode) else 0o600
        if storage is self.material:
            os.chmod(storage.path(name), (mode & 0o777) | keep)
        elif name:
            with storage.lock:
                entry = storage.entries.get(storage.entry_key(storage.normalize(name)))
                if entry and entry["kind"] == "file":
                    os.chmod(storage._data(entry), (mode & 0o777) | keep)
        return 0

    @_operation
    def utimens(self, path, times=None):
        storage, name = self._map(path, True)
        info = storage.info(name)
        if times is None:
            ns = None
        else:
            now = time.time_ns()
            def pick(value, current):
                v = int(value)
                if v in (1073741822, -2):  # UTIME_OMIT (Linux / macOS)
                    return current
                if v in (1073741823, -1):  # UTIME_NOW (Linux / macOS)
                    return now
                return v
            ns = (pick(times[0], info.st_atime_ns), pick(times[1], info.st_mtime_ns))
        if storage is self.material:
            os.utime(storage.path(name), ns=ns)
        elif name:
            with storage.lock:
                entry = storage.entries.get(storage.entry_key(storage.normalize(name)))
                if entry and entry["kind"] == "file":
                    os.utime(storage._data(entry), ns=ns)
        return 0

    @_operation
    def mkdir(self, path, mode):
        storage, name = self._map(path, True)
        storage.mkdir(name)

    @_operation
    def unlink(self, path):
        storage, name = self._map(path, True)
        storage.remove(name)

    rmdir = unlink

    @_operation
    def rename(self, old, new):
        source, a = self._map(old, True)
        dest, b = self._map(new, True)
        if source is not dest:
            raise OSError(errno.EXDEV, old)
        if a == b:
            return
        if source is self.material:
            source.move(a, b, True)
            return
        with source.lock:
            info = source.info(a)
            if stat.S_ISDIR(info.st_mode) or a.casefold() == b.casefold():
                raise OSError(errno.ENOTSUP, old)
            if info.st_size > 512 * 1024 * 1024:
                raise OSError(errno.ENOSPC, old)
            source.replace(b, source.read(a, 0, info.st_size))
            source.remove(a)

    def statfs(self, path):
        info = os.statvfs(self.view.directory)
        return {name: getattr(info, name) for name in ("f_bsize", "f_frsize", "f_blocks", "f_bfree",
                                                       "f_bavail", "f_files", "f_ffree", "f_namemax")}
