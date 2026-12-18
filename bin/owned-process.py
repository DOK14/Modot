"""Own a gated Windows job; no command runs before family ownership exists."""

# 主要引用或加载入口包括 `loop/workbench.py` 和 `harness_core.py`。

import argparse
import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from loop.process_family import Family
from loop import runtime as RT
from loop import core_runtime, win_efficiency
from loop.filelock import atomic_json


def _terminal_interrupt(signum, frame):
    # Windows 会向整个控制台广播 Ctrl+C。两个托管进程继续等待，
    # 让终端自己的 shell 和前台程序处理这次中断。
    return


def member(config):
    if sys.stdin.buffer.read(1) != b"G":
        return 125
    cfg = json.loads(Path(config).read_text(encoding="utf8"))
    if cfg.get("tty"):
        signal.signal(signal.SIGINT, _terminal_interrupt)
    if cfg["mode"] == "server":
        if os.environ.get("HARNESS_COMPILED_CORE"):
            from bin.server import main as serve

            return serve(cfg["args"])
        sys.path.extend(
            x for x in os.environ.get("PYTHONPATH", "").split(os.pathsep) if x
        )
        sys.argv = [str(ROOT / "bin/server.py"), *cfg["args"]]
        runpy.run_path(sys.argv[0], run_name="__main__")
        return 0
    console = (
        open("CONIN$", "rb", buffering=0)
        if cfg.get("tty") and os.name == "nt"
        else subprocess.DEVNULL
    )
    try:
        deadline = cfg.get("startDeadline")
        if deadline is not None and time.monotonic() >= deadline:
            return 124
        # 宿主终端命令仅继承常规用户环境，剥离 Modot 自身内部 HARNESS_* 变量（含凭据路径、服务端口和数据目录）。
        child_env = {
            k: v for k, v in os.environ.items() if not k.upper().startswith("HARNESS_")
        }
        for k, v in (cfg.get("extraEnv") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and not k.upper().startswith("HARNESS_"):
                child_env[k] = v
        return subprocess.Popen(cfg["argv"], cwd=cfg["cwd"], stdin=console, env=child_env).wait()
    finally:
        if hasattr(console, "close"):
            console.close()


def _watch_owner(owner_pid, owner_identity, stopped, stop_watch):
    """Wake immediately via the Windows kernel handle when the parent process exits."""
    if os.name != "nt" or not owner_pid or owner_identity in (None, "unknown"):
        return
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    k32.GetProcessTimes.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD

    # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    handle = k32.OpenProcess(0x00100000 | 0x1000, False, int(owner_pid))
    if not handle:
        if ctypes.get_last_error() == 87:
            stopped.set()
        return
    try:
        vals = [ctypes.c_ulonglong() for _ in range(4)]
        if not k32.GetProcessTimes(handle, *(ctypes.byref(v) for v in vals)):
            return
        if vals[1].value != 0 or str(vals[0].value) != str(owner_identity):
            stopped.set()
            return
        while not stop_watch.is_set() and not stopped.is_set():
            res = k32.WaitForSingleObject(handle, 250)
            if res == 0:  # WAIT_OBJECT_0: owner process terminated
                stopped.set()
                return
            if res != 0x00000102:  # Not WAIT_TIMEOUT
                return
    finally:
        k32.CloseHandle(handle)


def controller(config, server=False):
    cfg = json.loads(Path(config).read_text(encoding="utf8"))
    if cfg.get("tty"):
        signal.signal(signal.SIGINT, _terminal_interrupt)
    if os.name != "nt":
        raise RuntimeError("当前进程树所有权控制器仅支持 Windows")
    stopped = threading.Event()
    stop_watch = threading.Event()
    closing = threading.Event()
    family_lock = threading.Lock()
    pending_attach = []
    owner_pid = cfg.get("ownerPid")
    owner_identity = cfg.get("ownerIdentity")
    family = None

    def owner_dead():
        if not owner_pid:
            return False
        if owner_identity is None:
            return True
        if owner_identity == "unknown":
            return False
        return RT.identity(owner_pid) != owner_identity

    if server:

        def control():
            while True:
                line = sys.stdin.readline()
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                if text == "stop":
                    break
                if text.startswith("attach ") and owner_pid:
                    raw_pid = text[7:].strip()
                    if raw_pid.isdigit():
                        pid = int(raw_pid)
                        with family_lock:
                            if closing.is_set():
                                continue
                            if family is not None:
                                family.assign_pid(pid, expected_parent=owner_pid)
                            else:
                                pending_attach.append(pid)
                    continue
            stopped.set()

        threading.Thread(target=control, daemon=True).start()
    if owner_pid and owner_identity not in (None, "unknown"):
        threading.Thread(
            target=_watch_owner,
            args=(owner_pid, owner_identity, stopped, stop_watch),
            daemon=True,
        ).start()
    process = subprocess.Popen(
        core_runtime.command("owned-process.py", "--member", config, isolated=True),
        stdin=subprocess.PIPE,
    )
    code = 125
    confirmed = False
    try:
        created = Family(process, name=cfg.get("terminalJob"))
        with family_lock:
            family = created
            for pid in pending_attach:
                family.assign_pid(pid, expected_parent=owner_pid)
            pending_attach.clear()
        ownership = dict(
            nonce=cfg["nonce"],
            controllerPid=os.getpid(),
            controllerIdentity=RT.identity(os.getpid()),
            memberPid=process.pid,
            memberIdentity=RT.identity(process.pid),
            family="windows_job",
        )
        atomic_json(cfg["readyFile"], ownership)
        if cfg["mode"] == "command" and "permissionRevision" in cfg:
            from loop import permissions
            selected = permissions.profile(cfg.get('sessionId'))
            if selected["revision"] != cfg["permissionRevision"]:
                raise PermissionError("宿主执行授权已变化，未放行命令")
            if cfg.get("hostGrant"):
                permissions.redeem_shell(cfg)
            elif selected["sandboxMode"] != "danger-full-access":
                raise PermissionError("未开启本机完全访问")
        if server:
            print("HARNESS_OWNERSHIP " + json.dumps(ownership), flush=True)
        if stopped.is_set() or owner_dead():
            return code
        process.stdin.write(b"G")
        process.stdin.flush()
        process.stdin.close()
        if server:
            # 守护控制器本身只阻塞等待退出/管道指令，放行后端后切入 Win11 效率模式省电且不影响后端性能。
            win_efficiency.set_process_eco(True)
        while process.poll() is None:
            if stopped.wait(0.05):
                break
            deadline = cfg.get("startDeadline")
            if deadline is not None and time.monotonic() >= deadline:
                code = 124
                break
            if owner_dead():
                break
            try:
                stop = json.loads(Path(cfg["stopFile"]).read_text(encoding="utf8"))
                if stop.get("stop") and stop.get("nonce") == cfg["nonce"]:
                    break
            except (OSError, ValueError):
                pass
        else:
            code = process.returncode
    finally:
        stop_watch.set()
        with family_lock:
            closing.set()
            active_family = family
        if active_family:
            active_family.close()
            confirmed = True
        elif process.poll() is None:
            process.kill()  # Original Popen handle; member has not received gate.
        process.wait(timeout=8)
        atomic_json(
            cfg["exitFile"],
            dict(
                nonce=cfg["nonce"],
                exitCode=code,
                familyTerminationConfirmed=confirmed,
                finishedAt=time.time(),
            ),
        )
    return code


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--member")
    parser.add_argument("--config")
    parser.add_argument("--server", action="store_true")
    parser.add_argument("--owner-pid", type=int)
    args, rest = parser.parse_known_args()
    if args.member:
        return member(args.member)
    if args.server:
        from loop.paths import data_root

        directory = data_root() / "runs" / "desktop-owners" / uuid.uuid4().hex
        directory.mkdir(parents=True, exist_ok=True)
        args.config = str(directory / "config.json")
        server_cfg = dict(
            mode="server",
            args=rest,
            nonce=uuid.uuid4().hex,
            readyFile=str(directory / "ownership.json"),
            stopFile=str(directory / "stop.json"),
            exitFile=str(directory / "exit.json"),
        )
        if args.owner_pid:
            server_cfg["ownerPid"] = args.owner_pid
            server_cfg["ownerIdentity"] = RT.identity(args.owner_pid)
        atomic_json(args.config, server_cfg)
    return controller(args.config, args.server)


if __name__ == "__main__":
    sys.exit(main())
