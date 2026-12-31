"""Disposable project checks. Only the trusted controller runs outside the sandbox."""
from contextlib import nullcontext
import os
import logging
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
                logging.getLogger(__name__).error("隔离检查超过进程数或内存额度")
                return 137
        return child.returncode if child.returncode >= 0 else 128 - child.returncode
    finally:
        # A background job may still hold stdout after the command exits.
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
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

    def _finish(self):
        super()._finish()
        if self.workspace_lease and self.workspace_lease.get("posix") and self.base.exists():
            try:
                self._retire()
            except (OSError, W.Problem):
                pass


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
    (literal "/private") (literal "/private/var") (literal "/private/var/db") (literal "/private/etc")
    (literal "/var") (literal "/etc") (literal "/Library") (literal "/Library/Developer")
    (literal (param "BASE")))
(allow file-read* file-map-executable
    (literal "/") (literal "/var") (literal "/etc")
    (subpath "/System") (subpath "/bin") (subpath "/usr/bin") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/Library/Developer/CommandLineTools")
    (subpath "/private/var/select") (literal "/private/var/db/xcode_select_link")
    (subpath "/private/var/db/timezone") (literal "/private/etc/localtime")
    (literal "/private/etc/gitconfig") (literal "/private/etc/gitattributes")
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


_NODE_COMMANDS = frozenset({"node", "npm", "npx"})


def _darwin_homebrew_roots():
    if sys.platform != "darwin":
        return ()
    roots = []
    for raw in ("/opt/homebrew", "/usr/local"):
        path = Path(raw)
        if path.is_dir():
            try:
                roots.append(path.resolve())
            except OSError:
                roots.append(path)
    return tuple(dict.fromkeys(roots))


def _runtime_prefix(resolved_bin):
    parent = resolved_bin.parent
    return parent.parent if parent.name == "bin" else parent


def _resolve_command_with_deps(argv0, work, target, python, sandbox_path):
    if argv0 in ("python", "python3", tool_python(), str(python)):
        return str(python), True, ()
    roots = _allowed_roots(target, python)
    brew_roots = _darwin_homebrew_roots()
    name_low = Path(argv0).name.lower()

    def admit(resolved, command_value):
        if any(resolved.is_relative_to(root) for root in roots):
            return command_value, False, ()
        for brew in brew_roots:
            if resolved.is_relative_to(brew):
                return command_value, False, (brew,)
        if name_low in _NODE_COMMANDS:
            prefix = _runtime_prefix(resolved)
            # Admit explicit system/Homebrew/Node distribution trees (never home root or workspace).
            if prefix != Path("/") and prefix != Path.home().resolve() and not prefix.is_relative_to(target):
                return command_value, False, (prefix,)
        raise W.Problem("unsupported_runtime", "此运行时尚未适配强制隔离，未在宿主执行", 503)

    if os.sep in argv0:
        candidate = Path(argv0) if Path(argv0).is_absolute() else (work / argv0)
        try:
            exists = candidate.is_file()
        except OSError:
            exists = False
        if not exists:
            raise W.Problem("command_not_found", "在此执行环境找不到指定程序", 404)
        return admit(candidate.resolve(), argv0)
    search_parts = [sandbox_path]
    if brew_roots:
        search_parts.extend(str(r / "bin") for r in brew_roots)
    if name_low in _NODE_COMMANDS:
        if node_bin := os.environ.get("MODOT_NODE_BIN"):
            search_parts.insert(0, str(Path(node_bin).parent if Path(node_bin).is_file() else Path(node_bin)))
        if host_path := os.environ.get("PATH"):
            search_parts.append(host_path)
    found = executor.shutil.which(argv0, path=os.pathsep.join(p for p in search_parts if p)) or executor.shutil.which(argv0)
    if not found:
        raise W.Problem("command_not_found", "在此执行环境找不到指定程序", 404)
    return admit(Path(found).resolve(), found)


def _resolve_command(argv0, work, target, python, sandbox_path):
    cmd, is_python, _ = _resolve_command_with_deps(argv0, work, target, python, sandbox_path)
    return cmd, is_python


def _isolate(launcher, base, work, output, python, command, *, parser=False, deps=None, extra_rw=()):
    kind, binary = launcher
    scratch = base / "scratch"
    pybin, pylib = python.parent, Path(sys.base_prefix).resolve() / "lib"
    if deps is None:
        deps_list = []
    elif isinstance(deps, (str, Path)):
        deps_list = [Path(deps).resolve()]
    else:
        deps_list = list(dict.fromkeys(Path(d).resolve() for d in deps if d))
    rw_list = list(dict.fromkeys(Path(d).resolve() for d in extra_rw if d))
    if kind == "seatbelt":
        params = dict(BASE=base, SCRATCH=scratch, OUTPUT=output, PYBIN=pybin, PYLIB=pylib)
        policy = _SEATBELT
        # Allow stat/resolve traversal along intermediate parent directories
        # (e.g. /private/var/folders/... and ~/Applications/...) as parameters only.
        ancestors = list(dict.fromkeys(
            ancestor for root in (base, pybin, pylib, *deps_list, *rw_list)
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
        for idx, dep in enumerate(deps_list):
            key = "DEPS" if idx == 0 and len(deps_list) == 1 else f"DEP{idx}"
            params[key] = dep
            policy += f'(allow file-read* file-map-executable (subpath (param "{key}")))\n'
        for idx, rw in enumerate(rw_list):
            key = f"RW{idx}"
            params[key] = rw
            policy += f'(allow file-read* file-write* (subpath (param "{key}")))\n'
        return [binary, *(f"-D{k}={v}" for k, v in params.items()), "-p", policy, "--", *command]

    # WSL exercises the same copy, environment, stop and receipt paths, with
    # a Linux mount/PID/network namespace instead of pretending to run Seatbelt.
    args = [binary, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent",
            "--proc", "/proc", "--dev", "/dev"]
    if parser:
        args.append("--as-pid-1")
    for path in dict.fromkeys(map(Path, ("/usr/bin", "/usr/lib", "/usr/lib64", "/usr/share",
                                         "/usr/libexec", pybin, pylib, *deps_list))):
        if path.is_dir():
            args.extend(["--ro-bind", str(path), str(path)])
    for name in ("bin", "lib", "lib64"):
        args.extend(["--symlink", "usr/" + name, "/" + name])
    args.extend(["--ro-bind", str(base), str(base)])
    for path in dict.fromkeys((scratch, output, *rw_list)):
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
                record_view, include_record, working_directory, project_view,
                populate_workspace=None, workspace_scope=None, environment_id=None):
    from . import verification_workspace as pool

    if environment_id is not None and workspace_scope is None:
        raise W.Problem("invalid_scope", "准备环境只能用于有明确任务范围的隔离检查")
    if project_view is not None and populate_workspace is not None:
        raise W.Problem("invalid_scope", "沙箱草稿挂载不支持自定义工作区填充")
    launcher = _launcher()
    root = Path(cwd).resolve(strict=True)
    python = Path(tool_python()).resolve(strict=True)
    started = time.monotonic()
    env_lease = pool.posix_checkout(workspace_scope, environment_id) if environment_id is not None else None
    env_dir = (env_lease["base"] / "environment") if env_lease is not None else None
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
            elif populate_workspace is not None:
                validate()
                populate_workspace(target)
                validate()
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
        path_parts = [str(aliases), str(python.parent), "/usr/bin", "/bin"]
        env = dict(PATH=os.pathsep.join(path_parts), HOME=str(scratch),
                   TMPDIR=str(scratch), TMP=str(scratch), TEMP=str(scratch), LANG="en_US.UTF-8",
                   PYTHONPATH=os.pathsep.join(map(str, (target, target / "src"))),
                   PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1",
                   npm_config_cache=str(scratch / "npm-cache"),
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        command = []
        for arg in argv:
            path = Path(arg)
            if path.is_absolute() and path.is_relative_to(root):
                arg = str(target / path.relative_to(root))
            command.append(arg)
        command[0], is_python, runtime_deps = _resolve_command_with_deps(command[0], work, target, python, env["PATH"])
        if runtime_deps:
            dep_bins = [str(d / "bin") if (d / "bin").is_dir() else str(d) for d in runtime_deps]
            env["PATH"] = os.pathsep.join(dict.fromkeys([*path_parts[:2], *dep_bins, *path_parts[2:]]))
        if is_python:
            if python_utf8:
                command[1:1] = ["-X", "utf8"]
            if sys.dont_write_bytecode and "-B" not in command[1:4]:
                command[1:1] = ["-B"]
        if mount and mount.output_name:
            env["MODOT_TASK_OUTPUT"] = str(target / mount.output_name)
        if env_dir is not None:
            env["MODOT_TEST_ENV"] = str(env_dir)
        isolated = _isolate(launcher, base, work, output, python, command,
                            deps=runtime_deps, extra_rw=(env_dir,) if env_dir is not None else ())
        with W.git_observation.phase("before_spawn"):
            validate()
        native = _spawn(isolated, work, env, memory, processes, merge)
    except BaseException:
        if mount:
            mount.close()
        if env_lease is not None:
            pool.release(env_lease)
        executor._remove(base)
        raise
    if env_lease is not None:
        env_lease["lastCommand"] = list(argv)[:16]
    result = CheckProcess(native, native.stdin, base, base.name, native.stdout, native.stderr,
                          time_limit, defer_cleanup=True, retain_output=retain_output,
                          workspace_lease=env_lease, project_mount=mount)
    result.isolation = launcher[0] + ("-project-overlay" if mount else "-task-copy")
    result.startup_timings = dict(sourceSync=round((copied - started) * 1000))
    writable_dirs = [str(scratch), str(target / ".harness-check" if readonly_source else target)]
    if env_dir is not None:
        writable_dirs.append(str(env_dir))
    result.execution_environment = dict(
        cwd=str(work), workingDirectory=working_directory, temporaryDirectory=str(scratch),
        sourceMode="readonly" if readonly_source else "writable_copy",
        writableDirectories=writable_dirs, memoryLimitBytes=memory,
        resourceAccounting="session-rss-sampled")
    if env_lease is not None:
        result.execution_environment["environmentId"] = env_lease["environmentId"]
        result.execution_environment["preparationDirectory"] = "MODOT_TEST_ENV"
    if mount:
        result.execution_environment["sourceMode"] = "readonly_overlay" if readonly_source else "project_overlay"
        if mount.output_name:
            result.execution_environment["taskOutputDirectory"] = env["MODOT_TASK_OUTPUT"]
            result.execution_environment["writableDirectories"].append(env["MODOT_TASK_OUTPUT"])
    return result
