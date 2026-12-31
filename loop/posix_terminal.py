"""Host PTY for the workroom. Only called after the full-access check.

The desktop service owns the master and a control pipe. A small session leader
acquires the controlling tty, so the multithreaded service never runs Python
in a preexec_fn. EOF on the pipe also covers a crashed service.
"""
import codecs
import errno
import fcntl
import os
import signal
import struct
import subprocess
import sys
import termios
import threading


def _members(session):
    """Include background jobs, even when they redirected all three streams."""
    # Both Darwin and Linux ps support these columns. Darwin has no /proc.
    rows = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,stat="], stdin=subprocess.DEVNULL,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
    )
    for row in rows.splitlines():
        pid, state = row.split()
        pid = int(pid)
        if pid == session or state.startswith(b"Z"):
            continue
        try:
            if os.getsid(pid) == session:
                yield pid
        except (ProcessLookupError, PermissionError):
            continue


def _leader(pipe, command):
    # Keep the session owner alive for cleanup on hangup and Ctrl+C.
    # Caught signals revert to their defaults when the shell execs.
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
        signal.signal(sig, lambda *_: None)
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    if os.read(pipe, 1) != b"G":
        return 1
    child = subprocess.Popen(command)
    done = threading.Event()

    def wait_for_owner():
        os.read(pipe, 1)
        done.set()

    def wait_for_shell():
        child.wait()
        done.set()

    threading.Thread(target=wait_for_owner, daemon=True).start()
    threading.Thread(target=wait_for_shell, daemon=True).start()
    done.wait()
    # The shell can return a prompt while a job runs in another process
    # group. Recheck membership in our own live session before stopping it.
    session = os.getpid()
    for pid in _members(session):
        try:
            if os.getsid(pid) == session:
                os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return child.wait()


def _resize(fd, rows, cols):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class PosixTerminal:
    """Byte stream adapter used by the same input, resize and receipt routes as ConPTY."""

    def __init__(self, command, cwd, env, rows, cols):
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._lock = threading.Lock()
        self._master, slave = os.openpty()
        reader, self._control = os.pipe()
        try:
            _resize(slave, rows, cols)
            self._owner = subprocess.Popen(
                [sys.executable, "-I", "-B", __file__, str(reader), *command],
                stdin=slave, stdout=slave, stderr=slave, cwd=cwd,
                env=dict(env, TERM="xterm-256color"), pass_fds=(reader,),
                start_new_session=True,
            )
            self.pid = self._owner.pid
        except BaseException:
            os.close(self._master)
            os.close(self._control)
            raise
        finally:
            os.close(reader)
            os.close(slave)

    def start(self):
        with self._lock:
            if self._control is not None:
                os.write(self._control, b"G")

    def idle(self):
        # Only the shell itself (or startup before exec) can remain in an idle terminal.
        return self.isalive() and len(list(_members(self.pid))) <= 1

    def isalive(self):
        return self._owner.poll() is None

    @property
    def exitstatus(self):
        return self._owner.wait()

    def read(self, size):
        try:
            data = os.read(self._master, size)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux reports slave hangup as EIO.
                raise
            data = b""
        if not data:
            raise EOFError
        return self._decoder.decode(data)

    def write(self, text):
        data = memoryview(text.encode("utf-8"))
        with self._lock:
            while data:
                data = data[os.write(self._master, data):]

    def setwinsize(self, rows, cols):
        with self._lock:
            _resize(self._master, rows, cols)

    def terminate(self, force=True):
        with self._lock:
            if self._control is not None:
                os.close(self._control)
                self._control = None

    def close(self, force=True):
        self.terminate()
        self._owner.wait()
        with self._lock:
            os.close(self._master)
            self._master = None


if __name__ == "__main__":
    sys.exit(_leader(int(sys.argv[1]), sys.argv[2:]))
