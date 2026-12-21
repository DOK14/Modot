"""Disposable project checks. Only the trusted controller runs outside the sandbox."""
from contextlib import nullcontext
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time


def _session():
    # The controller remains session leader until its children are gone.
    rows = subprocess.check_output(
        ["/bin/ps", "-axo", "pid=,stat=,rss="], stdin=subprocess.DEVNULL,
        env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    for row in rows.splitlines():
        pid, state, rss = row.split()
        pid = int(pid)
        if pid == os.getpid() or state.startswith(b"Z"):
            continue
        try:
            if os.getsid(pid) == os.getpid():
                yield pid, int(rss) * 1024
        except (ProcessLookupError, PermissionError):
            pass


def _supervise(command, memory, processes, input_fd, stop_fd=0):
    # stop_fd is a private stop pipe. Neither it nor the owner's other handles
    # are passed to the sandbox. EOF also covers a crashed service.
    child = subprocess.Popen(command, stdin=input_fd, process_group=0, close_fds=True)
    if input_fd > 0:
        os.close(input_fd)
    try:
        while child.poll() is None:
            if select.select([stop_fd], [], [], .1)[0]:
                return 130
            usage = dict(_session())
            if sys.platform == "linux":
                usage.pop(child.pid, None)  # Outer bwrap waits for the PID namespace.
            if len(usage) > processes or sum(usage.values()) > memory:
                print("隔离检查超过进程数或内存额度", file=sys.stderr)
                return 137
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        # A background job may still hold stdout after the command exits.
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        child.wait()
        for pid, _ in _session():
            try:
                if os.getsid(pid) == os.getpid():
                    os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


if __name__ == "__main__":
    if len(sys.argv) >= 7 and sys.argv[1] == "--stop-fd":
        sys.exit(_supervise(sys.argv[6:], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[2])))
    sys.exit(_supervise(sys.argv[4:], int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])))


from . import safe_executor as executor, workbench as W
from .core_runtime import tool_python


class CheckProcess(executor.Process):
    def _close_native(self):
        # Popen reaps the controller in poll/wait. Its stdin is the family handle.
        pass

    def _retire(self):
        executor._remove(self.base)


# Dynamic paths are sandbox-exec parameters, never fragments of policy text.
_SEATBELT = """
(version 1)
(deny default)
(allow process-exec)
(allow signal process-info* (target same-sandbox))
(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name-prefix "kern.os")
    (sysctl-name "kern.argmax") (sysctl-name "kern.maxfilesperproc")
    (sysctl-name "kern.usrstack64") (sysctl-name "kern.version"))
(allow file-read-metadata (literal "/") (literal "/usr") (literal "/dev")
    (literal (param "BASE")))
(allow file-read* file-map-executable
    (subpath "/System") (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/Library/Developer/CommandLineTools")
    (subpath "/private/var/db/timezone") (literal "/private/etc/localtime")
    (literal "/dev/null") (literal "/dev/random") (literal "/dev/urandom")
    (subpath (param "PYBIN")) (subpath (param "PYLIB"))
    (subpath (param "BASE")))
(allow file-write-data (literal "/dev/null"))
(allow file-write* (subpath (param "SCRATCH")) (subpath (param "OUTPUT")))
"""


def _launcher():
    if sys.platform == "darwin":
        path = "/usr/bin/sandbox-exec"
        if os.access(path, os.X_OK):
            return "seatbelt", path
    if sys.platform == "linux":
        path = shutil.which("bwrap", path="/usr/bin:/usr/local/bin")
        if path:
            return "bubblewrap", path
    raise W.Problem("sandbox_unavailable", "找不到系统隔离执行器，未在宿主运行", 503)


def _allowed_roots(target, python):
    roots = [target, python.parent, Path("/bin"), Path("/usr/bin"), Path("/usr/lib")]
    if sys.platform == "darwin":
        roots.extend((Path("/System"), Path("/Library/Developer/CommandLineTools")))
    else:
        roots.extend((Path("/usr/lib64"), Path("/usr/libexec")))
    resolved = []
    for root in roots:
        try:
            resolved.append(root.resolve())
        except OSError:
            resolved.append(root)
    return tuple(dict.fromkeys(resolved))


def _resolve_command(argv0, work, target, python, sandbox_path):
    if argv0 in ("python", "python3", tool_python(), str(python)):
        return str(python), True
    roots = _allowed_roots(target, python)
    if os.sep in argv0:
        candidate = Path(argv0) if Path(argv0).is_absolute() else (work / argv0)
        try:
            exists = candidate.is_file()
        except OSError:
            exists = False
        if not exists:
            raise W.Problem("command_not_found", "在此执行环境找不到指定程序", 404)
        resolved = candidate.resolve()
        if not any(resolved.is_relative_to(root) for root in roots):
            raise W.Problem("unsupported_runtime", "此运行时尚未适配强制隔离，未在宿主执行", 503)
        return argv0, False
    found = executor.shutil.which(argv0, path=sandbox_path) or executor.shutil.which(argv0)
    if not found:
        raise W.Problem("command_not_found", "在此执行环境找不到指定程序", 404)
    resolved = Path(found).resolve()
    if not any(resolved.is_relative_to(root) for root in roots):
        raise W.Problem("unsupported_runtime", "此运行时尚未适配强制隔离，未在宿主执行", 503)
    return found, False


def _isolate(launcher, base, work, output, python, command, *, parser=False, deps=None):
    kind, binary = launcher
    scratch = base / "scratch"
    pybin, pylib = python.parent, Path(sys.base_prefix).resolve() / "lib"
    if kind == "seatbelt":
        params = dict(BASE=base, SCRATCH=scratch, OUTPUT=output, PYBIN=pybin, PYLIB=pylib)
        policy = _SEATBELT
        # Allow stat/resolve traversal along intermediate parent directories
        # (e.g. /private/var/folders/... and ~/Applications/...) as parameters only.
        ancestors = list(dict.fromkeys(
            ancestor for root in (base, pybin, pylib, *((deps,) if deps else ()))
            for ancestor in reversed(root.parents)
            if str(ancestor) not in {"/", "/usr", "/dev"}
        ))
        if ancestors:
            names = []
            for idx, ancestor in enumerate(ancestors):
                key = f"ANC{idx}"
                params[key] = ancestor
                names.append(f'(literal (param "{key}"))')
            policy += "(allow file-read-metadata " + " ".join(names) + ")\n"
        if not parser:
            policy += "(allow process-fork)\n"
        if deps:
            params["DEPS"] = deps
            policy += '(allow file-read* file-map-executable (subpath (param "DEPS")))\n'
        return [binary, *(f"-D{k}={v}" for k, v in params.items()), "-p", policy, "--", *command]

    # WSL exercises the same copy, environment, stop and receipt paths, with
    # a Linux mount/PID/network namespace instead of pretending to run Seatbelt.
    args = [binary, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
            "--proc", "/proc", "--dev", "/dev"]
    if parser:
        args.append("--as-pid-1")
    for path in dict.fromkeys(map(Path, ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share",
                                         "/usr/libexec", pybin, pylib, deps or pylib))):
        if path.is_dir():
            args.extend(["--ro-bind", str(path), str(path)])
    for name in ("bin", "lib", "lib64"):
        args.extend(["--symlink", "usr/" + name, "/" + name])
    args.extend(["--ro-bind", str(base), str(base)])
    for path in dict.fromkeys((scratch, output)):
        args.extend(["--bind", str(path), str(path)])
    return [*args, "--remount-ro", "/", "--chdir", str(work), "--", *command]


def _spawn(isolated, work, env, memory, processes, merge, stream=None):
    if stream is not None and (stream.writable() or not stream.seekable()):
        raise ValueError("解析输入必须是可定位的只读文件")
    handles = (stream.fileno(),) if stream is not None else ()
    return subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", __file__, str(memory), str(processes),
         str(handles[0] if handles else subprocess.DEVNULL), *isolated],
        cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, pass_fds=handles,
        stderr=subprocess.STDOUT if merge else subprocess.PIPE, start_new_session=True)


class _StopHandle:
    def __init__(self, fd):
        self._fd = fd

    def close(self):
        fd = self._fd
        if fd is not None:
            self._fd = None
            try:
                os.close(fd)
            except OSError:
                pass


def _spawn_duplex(isolated, work, env, memory, processes, merge):
    stop_r, stop_w = os.pipe()
    in_r, in_w = os.pipe()
    try:
        native = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", __file__, "--stop-fd", str(stop_r),
             str(memory), str(processes), "0", *isolated],
            cwd=work, env=env, stdin=in_r, stdout=subprocess.PIPE, pass_fds=(stop_r,),
            stderr=subprocess.STDOUT if merge else subprocess.PIPE, start_new_session=True)
    except BaseException:
        for fd in (stop_r, stop_w, in_r, in_w):
            os.close(fd)
        raise
    os.close(stop_r)
    os.close(in_r)
    return native, _StopHandle(stop_w), os.fdopen(in_w, "wb", buffering=0)


def start_plugin(argv, *, cwd, validate, memory, processes, time_limit, verify_copy):
    launcher = _launcher()
    root = Path(cwd).resolve(strict=True)
    python = Path(tool_python()).resolve(strict=True)
    if Path(argv[0]).name.lower() not in {"python", "python3", "python.exe", python.name.lower()}:
        raise W.Problem("unsupported_runtime", "隔离插件仅支持 Python 入口脚本", 503)
    base = Path(tempfile.mkdtemp(prefix="harness-task-")).resolve()
    target, scratch = base / "workspace", base / "scratch"
    try:
        scratch.mkdir()
        target.mkdir()
        validate()
        executor._copy(root, target)
        verify_copy(target)
        validate()
        command = [str(python), "-B", "-s", *argv[1:]]
        env = dict(PATH="/usr/bin:/bin", HOME=str(scratch), TMPDIR=str(scratch),
                   TMP=str(scratch), TEMP=str(scratch), LANG="en_US.UTF-8",
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        isolated = _isolate(launcher, base, target, target, python, command, parser=True)
        native, stop_handle, stdin = _spawn_duplex(isolated, target, env, memory, processes, False)
    except BaseException:
        executor._remove(base)
        raise
    result = CheckProcess(native, stop_handle, base, base.name, native.stdout, native.stderr,
                          time_limit=time_limit, stdin=stdin, defer_cleanup=False)
    result.isolation = launcher[0] + "-plugin"
    return result


def start_parser(root, worker, deps, stream):
    launcher = _launcher()
    python = Path(tool_python()).resolve(strict=True)
    base = Path(tempfile.mkdtemp(prefix="harness-task-")).resolve()
    work, scratch = base / "workspace", base / "scratch"
    try:
        scratch.mkdir()
        executor._copy(root, work)
        command = [str(python), "-B", "-S", "-P", worker, "request.json"]
        env = dict(HOME=str(scratch), TMPDIR=str(scratch), PATH="/usr/bin:/bin",
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
        if deps:
            env["PYTHONPATH"] = str(deps)
        isolated = _isolate(launcher, base, work, scratch, python, command, parser=True, deps=deps)
        native = _spawn(isolated, work, env, 256 * 1024 * 1024, 1, False, stream)
    except BaseException:
        executor._remove(base)
        raise
    result = CheckProcess(native, native.stdin, base, base.name, native.stdout, native.stderr,
                          time_limit=8, defer_cleanup=True)
    result.isolation = launcher[0] + "-parser"
    return result


def start_check(argv, *, cwd, merge, validate, memory, processes, time_limit, verify_copy,
                trusted_source, retain_output, source_guard, readonly_source, python_utf8,
                record_view, include_record, working_directory, project_view):
    launcher = _launcher()
    root = Path(cwd).resolve(strict=True)
    python = Path(tool_python()).resolve(strict=True)
    started = time.monotonic()
    base = Path(tempfile.mkdtemp(prefix="harness-task-")).resolve()
    target, scratch = base / "workspace", base / "scratch"
    mount = None
    try:
        scratch.mkdir()
        target.mkdir()
        with record_view() if record_view else nullcontext((None, None, None)) as (record, _, stage):
            excluded = frozenset(name for name in (stage, None if include_record else record) if name)
            if project_view is not None:
                from .posix_mount import Mount
                validate()
                if project_view.project != root:
                    raise W.Problem("unsupported_project_view", "草稿与命令工作目录不匹配", 409)
                mount = Mount(project_view, target, readonly_source, excluded)
                mount.wait_ready(validate)
            else:
                with source_guard() if source_guard else nullcontext():
                    validate()
                    executor._copy(root, target, trusted=trusted_source, excluded=excluded)
                    validate()
            copied = time.monotonic()
            verify_copy(mount.material.root if mount else target)
        work = W.file_path_from_root(target, working_directory)
        if not work.is_dir():
            raise W.Problem("invalid_directory", "所选目录不存在于本次隔离副本", 409)
        output = target
        if readonly_source and not mount:
            output = target / ".harness-check"
            output.mkdir(exist_ok=True)
        aliases = base / "bin"
        aliases.mkdir()
        for name in ("python", "python3"):
            (aliases / name).symlink_to(python)
        env = dict(PATH=f"{aliases}:{python.parent}:/usr/bin:/bin", HOME=str(scratch),
                   TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch), LANG="en_US.UTF-8",
                   PYTHONPATH=os.pathsep.join(map(str, (target, target / "src"))),
                   PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        command = []
        for arg in argv:
            path = Path(arg)
            if path.is_absolute() and path.is_relative_to(root):
                arg = str(target / path.relative_to(root))
            command.append(arg)
        command[0], is_python = _resolve_command(command[0], work, target, python, env["PATH"])
        if is_python and python_utf8:
            command[1:1] = ["-X", "utf8"]
        if mount and mount.output_name:
            env["MODOT_TASK_OUTPUT"] = str(target / mount.output_name)
        isolated = _isolate(launcher, base, work, output, python, command)
        with W.git_observation.phase("before_spawn"):
            validate()
        native = _spawn(isolated, work, env, memory, processes, merge)
    except BaseException:
        if mount:
            mount.close()
        executor._remove(base)
        raise
    result = CheckProcess(native, native.stdin, base, base.name, native.stdout, native.stderr,
                          time_limit, defer_cleanup=True, retain_output=retain_output, project_mount=mount)
    result.isolation = launcher[0] + ("-project-overlay" if mount else "-task-copy")
    result.startup_timings = dict(sourceSync=round((copied - started) * 1000))
    result.execution_environment = dict(
        cwd=str(work), workingDirectory=working_directory, temporaryDirectory=str(scratch),
        sourceMode="readonly" if readonly_source else "writable_copy",
        writableDirectories=[str(scratch), str(target / ".harness-check" if readonly_source else target)], memoryLimitBytes=memory,
        resourceAccounting="session-rss-sampled")
    if mount:
        result.execution_environment["sourceMode"] = "readonly_overlay" if readonly_source else "project_overlay"
        if mount.output_name:
            result.execution_environment["taskOutputDirectory"] = env["MODOT_TASK_OUTPUT"]
            result.execution_environment["writableDirectories"].append(env["MODOT_TASK_OUTPUT"])
    return result
