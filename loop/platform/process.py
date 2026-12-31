"""Cross-platform process-tree teardown, CPU sampling, and terminal helpers."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from typing import Any

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def kill_process_tree(proc: subprocess.Popen) -> None:
    """Terminate a child process and its descendants on Windows or POSIX."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=3.0,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    else:
        # POSIX sub-processes spawned with start_new_session=True lead their
        # process group; send SIGTERM then SIGKILL to avoid orphaned children.
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = None
        if pgid and pgid == proc.pid:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 0.35
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.03)
            if proc.poll() is None:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1.5)
    except Exception:
        pass


def parse_ps_cputime_sec(raw: str) -> float | None:
    """Parse POSIX/BSD `ps -o time=` formats (`MM:SS.cc`, `MM:SS`, `HH:MM:SS`, `D-HH:MM:SS`)."""
    s = str(raw or "").strip()
    if not s:
        return None
    days = 0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = int(d_part)
        except ValueError:
            return None
        if days < 0:
            return None
    parts = s.split(":")
    try:
        if len(parts) == 2:
            mins = int(parts[0])
            secs = float(parts[1])
            hrs = 0
        elif len(parts) == 3:
            hrs = int(parts[0])
            mins = int(parts[1])
            secs = float(parts[2])
        else:
            return None
    except ValueError:
        return None
    if hrs < 0 or mins < 0 or secs < 0:
        return None
    return float(days * 86400 + hrs * 3600 + mins * 60) + secs


def _sum_process_tree_cpu(
    rpid: int,
    alive_pids: set[int],
    children_map: dict[int, list[int]],
    cpu_by_pid: dict[int, float],
) -> float | None:
    if rpid not in alive_pids:
        return None
    total_cpu = 0.0
    sampled_any = False
    queue_p = [rpid]
    seen_p: set[int] = set()
    while queue_p and len(seen_p) < 128:
        cur = queue_p.pop(0)
        if cur in seen_p:
            continue
        seen_p.add(cur)
        if cur in cpu_by_pid:
            total_cpu += cpu_by_pid[cur]
            sampled_any = True
        for ch in children_map.get(cur, ()):
            if ch not in seen_p:
                queue_p.append(ch)
    return total_cpu if sampled_any else None


def sample_linux_proc_tree_cpu_sec(rpid: int) -> float | None:
    """Sample cumulative process-tree CPU seconds from Linux `/proc`."""
    proc_root = Path("/proc")
    if not (proc_root / str(rpid) / "stat").is_file():
        return None
    try:
        ticks = float(os.sysconf(os.sysconf_names["SC_CLK_TCK"]) or 100)
        children_map: dict[int, list[int]] = {}
        cpu_by_pid: dict[int, float] = {}
        alive_pids: set[int] = set()
        for entry in os.scandir(proc_root):
            if not entry.name.isdigit():
                continue
            pid_i = int(entry.name)
            try:
                raw_stat = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            parts = raw_stat.rsplit(")", 1)[-1].split()
            if len(parts) < 15:
                continue
            try:
                ppid_i = int(parts[1])
                cpu_ticks = int(parts[11]) + int(parts[12]) + int(parts[13]) + int(parts[14])
            except ValueError:
                continue
            alive_pids.add(pid_i)
            children_map.setdefault(ppid_i, []).append(pid_i)
            cpu_by_pid[pid_i] = cpu_ticks / ticks
        return _sum_process_tree_cpu(rpid, alive_pids, children_map, cpu_by_pid)
    except Exception:
        return None


def sample_posix_process_tree_cpu_sec(rpid: int) -> float | None:
    """Sample cumulative process-tree CPU seconds via `ps -eo pid=,ppid=,time=`."""
    ps_bin = "/bin/ps" if os.path.exists("/bin/ps") else (shutil.which("ps") or "ps")
    try:
        proc = subprocess.run(
            [ps_bin, "-eo", "pid=,ppid=,time="],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
        if proc.returncode != 0:
            return None
    except Exception:
        return None

    children_map: dict[int, list[int]] = {}
    cpu_by_pid: dict[int, float] = {}
    alive_pids: set[int] = set()
    for line in (proc.stdout or "").splitlines():
        cols = line.strip().split(None, 2)
        if len(cols) < 3:
            continue
        try:
            pid_i = int(cols[0])
            ppid_i = int(cols[1])
        except ValueError:
            continue
        alive_pids.add(pid_i)
        children_map.setdefault(ppid_i, []).append(pid_i)
        csec = parse_ps_cputime_sec(cols[2])
        if csec is not None:
            cpu_by_pid[pid_i] = csec

    return _sum_process_tree_cpu(rpid, alive_pids, children_map, cpu_by_pid)


def default_terminal() -> list[str]:
    """Return the default interactive shell argv for the current OS."""
    return [os.environ.get("COMSPEC", "cmd.exe")] if os.name == "nt" else ["/bin/sh"]


def configure_terminal_env(env: dict[str, str], *, posix_pty: bool, interactive: bool) -> None:
    """Inject OSC 133 prompt markers for default interactive shells."""
    if posix_pty and interactive:
        # /bin/sh reads PS1 in interactive mode. Use BEL so the shell never
        # treats an OSC terminator's backslash as part of the prompt text.
        env["PS1"] = "\x1b]133;A\x07$ "
    elif interactive:
        # Default cmd emits OSC 133 prompt marker before each prompt while
        # preserving the existing PROMPT text.
        env["PROMPT"] = "$E]133;A$E\\" + (env.get("PROMPT") or "$P$G")


def spawn_posix_terminal(
    command: list[str],
    cwd: str,
    env: dict[str, str],
    safe_extra_env: dict[str, str] | None,
    rows: int,
    cols: int,
) -> Any:
    """Lazily import and start PosixTerminal (POSIX only)."""
    from ..posix_terminal import PosixTerminal

    pty_env = {k: v for k, v in env.items() if not k.upper().startswith("HARNESS_")}
    if safe_extra_env:
        pty_env.update(safe_extra_env)
    return PosixTerminal(command, cwd, pty_env, rows, cols)


def posix_terminal_idle(processes: dict[str, Any], process_id: str) -> bool:
    """Return whether a tracked PosixTerminal has no background session jobs."""
    terminal = processes.get(process_id)
    return terminal is not None and terminal.idle()


def validate_extra_env(extra_env: Any, problem_cls: type[Exception]) -> dict[str, str]:
    """Validate optional user-supplied environment overrides, blocking HARNESS_* keys."""
    safe_extra_env: dict[str, str] = {}
    if extra_env is None:
        return safe_extra_env
    if not isinstance(extra_env, dict):
        raise problem_cls("invalid_env", "环境变量须为键值对象", 400)
    for ek, ev in extra_env.items():
        if (
            not isinstance(ek, str)
            or not isinstance(ev, str)
            or ek.upper().startswith("HARNESS_")
            or "\0" in ek
            or "\0" in ev
        ):
            raise problem_cls("invalid_env", "环境变量包含无效或受保护键名", 400)
        safe_extra_env[ek] = ev
    return safe_extra_env


__all__ = [
    "configure_terminal_env",
    "default_terminal",
    "kill_process_tree",
    "parse_ps_cputime_sec",
    "posix_terminal_idle",
    "sample_linux_proc_tree_cpu_sec",
    "sample_posix_process_tree_cpu_sec",
    "spawn_posix_terminal",
    "validate_extra_env",
]
