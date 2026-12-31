"""Command-scoped FUSE projection of the existing transactional project view.

Each FUSE mount runs in its own lightweight helper subprocess over an inherited Unix
socketpair, avoiding libfuse/macFUSE process-global signal-handler collisions when
multiple sandbox drafts are mounted concurrently.
"""

import errno
from functools import wraps
import json
import os
from pathlib import Path
import socket
import stat
import struct
import subprocess
import sys
import threading
import time

_HEADER = struct.Struct("!II")


def _recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise EOFError("fuse rpc closed")
        buf.extend(chunk)
    return bytes(buf)


def _send_msg(sock, meta, payload=b""):
    meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    sock.sendall(_HEADER.pack(len(meta_bytes), len(payload)) + meta_bytes + payload)


def _recv_msg(sock):
    meta_len, payload_len = _HEADER.unpack(_recv_exact(sock, _HEADER.size))
    meta = json.loads(_recv_exact(sock, meta_len).decode("utf-8"))
    payload = _recv_exact(sock, payload_len) if payload_len else b""
    return meta, payload


def _serve_fuse_subprocess(sock_fd, target):
    from mfusepy import FUSE, FuseOSError, Operations

    sock = socket.fromfd(sock_fd, socket.AF_UNIX, socket.SOCK_STREAM)
    os.close(sock_fd)

    class _ProxyFS(Operations):
        use_ns = True

        def _rpc(self, op, args=(), payload=b""):
            _send_msg(sock, {"op": op, "args": list(args)}, payload)
            resp, data = _recv_msg(sock)
            if not resp.get("ok"):
                raise FuseOSError(int(resp.get("errno") or errno.EACCES))
            return data if resp.get("bytes") else resp.get("val")

        def init(self, path):
            _send_msg(sock, {"event": "ready"})
            _recv_msg(sock)

        def getattr(self, path, fh=None):
            return self._rpc("getattr", (path, fh))

        def readdir(self, path, fh):
            return self._rpc("readdir", (path, fh))

        def open(self, path, flags):
            return self._rpc("open", (path, flags))

        def create(self, path, mode, fi=None):
            return self._rpc("create", (path, mode))

        def read(self, path, size, offset, fh):
            return self._rpc("read", (path, size, offset, fh))

        def write(self, path, data, offset, fh):
            return self._rpc("write", (path, offset, fh), bytes(data))

        def flush(self, path, fh):
            return self._rpc("flush", (path, fh))

        def fsync(self, path, datasync, fh):
            return self._rpc("fsync", (path, datasync, fh))

        def truncate(self, path, length, fh=None):
            return self._rpc("truncate", (path, length, fh))

        def chmod(self, path, mode):
            return self._rpc("chmod", (path, mode))

        def utimens(self, path, times=None):
            packed = [int(times[0]), int(times[1])] if times is not None else None
            return self._rpc("utimens", (path, packed))

        def mkdir(self, path, mode):
            return self._rpc("mkdir", (path, mode))

        def unlink(self, path):
            return self._rpc("unlink", (path,))

        def rmdir(self, path):
            return self._rpc("rmdir", (path,))

        def rename(self, old, new):
            return self._rpc("rename", (old, new))

        def statfs(self, path):
            return self._rpc("statfs", (path,))

    try:
        FUSE(_ProxyFS(), target, foreground=True, nothreads=True, fsname="Modot",
             attr_timeout=0, entry_timeout=0, negative_timeout=0)
        return 0
    except BaseException as error:
        try:
            _send_msg(sock, {"event": "error", "error": str(error)})
        except OSError:
            pass
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--serve-fuse":
        sys.exit(_serve_fuse_subprocess(int(sys.argv[2]), sys.argv[3]))
    sys.exit(2)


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
            import mfusepy  # noqa: F401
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

        parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock = parent_sock
        try:
            self._proc = subprocess.Popen(
                [sys.executable, "-B", __file__, "--serve-fuse", str(child_sock.fileno()), str(target)],
                pass_fds=(child_sock.fileno(),),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except BaseException:
            parent_sock.close()
            child_sock.close()
            raise
        child_sock.close()

        self.thread = threading.Thread(target=self._dispatch_rpc, name="project-fuse-rpc", daemon=True)
        self.thread.start()

    def _dispatch_rpc(self):
        try:
            while True:
                msg, payload = _recv_msg(self._sock)
                event = msg.get("event")
                if event == "ready":
                    self.init(str(self.target))
                    _send_msg(self._sock, {"ok": True})
                    continue
                if event == "error":
                    self.error = RuntimeError(msg.get("error") or "FUSE failed")
                    self.ready.set()
                    return
                op = msg.get("op")
                args = msg.get("args") or []
                try:
                    if op == "write":
                        res = self.write(args[0], payload, args[1], args[2])
                        _send_msg(self._sock, {"ok": True, "val": res})
                    elif op == "read":
                        data = self.read(*args)
                        _send_msg(self._sock, {"ok": True, "bytes": True}, data)
                    elif op in {
                        "getattr", "readdir", "open", "create", "flush", "fsync",
                        "truncate", "chmod", "utimens", "mkdir", "unlink", "rmdir", "rename", "statfs",
                    }:
                        res = getattr(self, op)(*args)
                        _send_msg(self._sock, {"ok": True, "val": res})
                    else:
                        _send_msg(self._sock, {"ok": False, "errno": errno.ENOSYS})
                except OSError as error:
                    _send_msg(self._sock, {"ok": False, "errno": error.errno or errno.EACCES})
                except Exception:
                    _send_msg(self._sock, {"ok": False, "errno": errno.EIO})
        except (EOFError, OSError):
            pass
        finally:
            self.ready.set()

    def init(self, path):
        self.ready.set()

    def wait_ready(self, validate):
        if (not self.ready.wait(30) or self.error or not self.thread.is_alive()
                or self._proc.poll() is not None or not os.path.ismount(self.target)):
            err_detail = self.error
            if err_detail is None and self._proc.stderr:
                try:
                    self._proc.wait(timeout=1)
                    err_detail = self._proc.stderr.read().decode("utf-8", "replace").strip() or "未就绪"
                except Exception:
                    err_detail = "未就绪"
            self._abort_unregistered()
            raise W.Problem("project_mount_unavailable", f"无法挂载沙箱草稿，请检查 FUSE 服务：{err_detail}", 503)
        try:
            validate()
        except BaseException:
            self._abort_unregistered()
            raise
        with self.view.lock:
            self.view.record.setdefault("mounts", []).append(self.attachment)
            self.view.save()

    def _abort_unregistered(self):
        try:
            if os.path.ismount(self.target):
                detach(self.attachment)
        except Exception:
            pass
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        if self._proc.poll() is None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=5)
            except Exception:
                pass
        if self._proc.stderr:
            try:
                self._proc.stderr.close()
            except OSError:
                pass
        self.thread.join(timeout=5)
        self.material.discard()

    def close(self):
        detach(self.attachment)
        try:
            self._proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._proc.kill()
            self._proc.wait(timeout=5)
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass
        if self._proc.stderr:
            try:
                self._proc.stderr.close()
            except OSError:
                pass
        self.thread.join(10)
        if self.thread.is_alive() or self._proc.poll() is None:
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
