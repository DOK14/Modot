"""DAP transport owned by the workbench backend, independent of renderer reloads."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import uuid

from .. import core_runtime, netguard as NG


def _wb():
    return sys.modules["loop.workbench"]


class Debugger:
    """DAP transport owned by the backend, independent of renderer reloads."""

    # 创建并持有调试适配器的进程与通信状态，所有请求沿同一会话发送。
    def __init__(self, w, on_closed=None):
        from .. import permissions
        permission_revision = permissions.profile()["revision"]
        _wb().require_host_transport("debug", permissions.effective_sandbox())
        if importlib.util.find_spec("debugpy") is None:
            raise _wb().Problem("unavailable", "请安装 debugpy", 503)
        self.id = uuid.uuid4().hex
        self.on_closed = on_closed
        self.workspace = w
        self.messages = []
        self.first = 0
        self.messageBytes = 0
        self.phase = "starting"
        self.stoppedThread = None
        self.lock = _wb().threading.Lock()
        self.write_lock = _wb().threading.Lock()
        self.close_lock = _wb().threading.RLock()
        self.seq = 0
        self.secret_evaluations = set()
        env, _ = NG.for_child()
        self.p = subprocess.Popen(
            [core_runtime.tool_python(), "-B", "-m", "debugpy.adapter"],
            cwd=w["path"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name != "nt",
            creationflags=(0x08000000 | 0x00000004) if os.name == "nt" else 0,
        )
        from ..process_family import Family

        try:
            self.family = Family(self.p)
            if permissions.profile()["revision"] != permission_revision or permissions.effective_sandbox() != "danger-full-access":
                self.family.close()
                raise _wb().Problem("permission_changed", "启动期间权限变化，未执行", 409)
            if os.name == "nt":
                from .. import isolate

                if not isolate.resume(self.p.pid):
                    self.family.close()
                    raise OSError("调试进程未能恢复执行")
        except Exception:
            self.p.kill()
            self.p.wait(timeout=5)
            self.p.stdin.close()
            self.p.stdout.close()
            raise
        self.closed = False
        permissions.watch_host(lambda:not self.closed and self.p.poll() is None,self.close,permission_revision)
        _wb().threading.Thread(target=self.collect, daemon=True).start()

    # 解析适配器消息并按序写入调试记录，更新可确认的进程和线程状态。
    def collect(self):
        try:
            while True:
                length = 0
                header_bytes = 0
                while True:
                    line = self.p.stdout.readline(8193)
                    header_bytes += len(line)
                    if header_bytes > 8192 or len(line) > 8192:
                        raise ValueError("DAP header too large")
                    if not line:
                        raise ValueError("DAP stream closed")
                    if line == b"\r\n":
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                if length <= 0 or length > _wb().LIMIT:
                    raise ValueError("DAP content length invalid")
                message = json.loads(self.p.stdout.read(length))
                with self.lock:
                    from ..evidence_redaction import redact, MASK

                    if message.get("request_seq") in self.secret_evaluations:
                        self.secret_evaluations.discard(message["request_seq"])
                        message["body"] = dict(
                            message.get("body", {}), result=MASK, variablesReference=0
                        )
                    message = redact(message)
                    self.messages.append(message)
                    self.messageBytes += len(json.dumps(message).encode())
                    if message.get("event") == "stopped":
                        self.phase = "stopped"
                        self.stoppedThread = (message.get("body") or {}).get("threadId")
                    if message.get("event") == "continued":
                        self.phase = "running"
                        self.stoppedThread = None
                    if message.get("event") in {"exited", "terminated"}:
                        self.phase = "exited"
                        self.stoppedThread = None
                    while (
                        len(self.messages) > 2000
                        or self.messageBytes > 16 * 1024 * 1024
                    ):
                        old = self.messages.pop(0)
                        self.messageBytes -= len(json.dumps(old).encode())
                        self.first += 1
        except (OSError, ValueError, RecursionError):
            self.phase = "unknown"
            if self.p.poll() is None:
                self.p.kill()

    # 按受控协议命令生成请求并保留序号，响应沿原序号匹配。
    def send(self, command, args):
        if command not in {
            "initialize",
            "launch",
            "attach",
            "setBreakpoints",
            "setExceptionBreakpoints",
            "configurationDone",
            "threads",
            "stackTrace",
            "scopes",
            "variables",
            "continue",
            "next",
            "stepIn",
            "stepOut",
            "pause",
            "disconnect",
            "evaluate",
        }:
            raise _wb().Problem("invalid_debug_command", "不支持的调试命令")
        if command == "launch":
            launch_cwd = self.workspace["path"]
            if args.get("cwd"):
                resolved_cwd = _wb().file_path(self.workspace, args["cwd"])
                if not resolved_cwd.is_dir():
                    raise _wb().Problem("invalid_directory", "所选调试工作目录不存在", 400)
                launch_cwd = str(resolved_cwd)
            launch_args = dict(args, cwd=launch_cwd, console="internalConsole")
            if args.get("module"):
                mod = str(args["module"]).strip()
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*", mod):
                    raise _wb().Problem("invalid_program", "Python 模块名无效")
                launch_args["module"] = mod
                launch_args.pop("program", None)
            else:
                program = _wb().file_path(self.workspace, args.get("program", ""))
                if not program.is_file():
                    raise _wb().Problem("not_found", "请选择 Python 程序", 404)
                launch_args["program"] = str(program)
            if args.get("python"):
                py_target = _wb().file_path(self.workspace, args["python"])
                if not py_target.is_file() or not py_target.stem.lower().startswith("python"):
                    raise _wb().Problem("invalid_python", "所选虚拟环境 Python 不可用", 400)
                launch_args["python"] = str(py_target)
            args = launch_args
        if command == "variables":
            args = dict(
                args,
                start=max(0, int(args.get("start", 0))),
                count=min(200, max(1, int(args.get("count", 200)))),
            )
        if command == "stackTrace":
            args = dict(args, levels=min(100, max(1, int(args.get("levels", 50)))))
        if command == "setBreakpoints":
            args = dict(
                args,
                source=dict(
                    args.get("source") or {},
                    path=str(
                        _wb().file_path(
                            self.workspace, (args.get("source") or {}).get("path", "")
                        )
                    ),
                ),
            )
        # DAP 请求序号用于关联回复；敏感求值先登记身份，后续日志处理可据此避免泄漏求值结果。
        with self.lock:
            self.seq += 1
            seq = self.seq
            if command == "evaluate":
                from ..evidence_redaction import SENSITIVE

                if SENSITIVE.search(str(args.get("expression", ""))):
                    if len(self.secret_evaluations) >= 1000:
                        raise _wb().Problem("debug_pending_limit", "未确认求值过多", 429)
                    self.secret_evaluations.add(seq)
        message = {"seq": seq, "type": "request", "command": command, "arguments": args}
        b = json.dumps(message).encode()
        if len(b) > _wb().LIMIT:
            raise _wb().Problem("debug_payload_too_large", "调试命令超出大小限制", 413)
        finished = _wb().threading.Event()
        failure = []

        def write():
            try:
                if not self.write_lock.acquire(timeout=5):
                    raise OSError("DAP write busy")
                try:
                    self.p.stdin.write(
                        ("Content-Length: %d\r\n\r\n" % len(b)).encode() + b
                    )
                    self.p.stdin.flush()
                finally:
                    self.write_lock.release()
            except (OSError, ValueError) as error:
                failure.append(error)
            finally:
                finished.set()

        _wb().threading.Thread(target=write, daemon=True).start()
        # 写入超时意味着发送状态未知，不能重发有副作用的调试命令；终止原持有连接后交给调用方核对。
        if not finished.wait(5):
            self.phase = "unknown"
            if self.p.poll() is None:
                self.p.kill()
            raise _wb().Problem("debug_send_timeout", "调试发送未确认", 504)
        if failure:
            raise _wb().Problem("debug_transport_failed", "调试连接已失效", 409)
        return {"seq": seq}

    # 用同一关闭锁保证调试适配器按实际进程归属回收。
    def close(self):
        with self.close_lock:
            if self.closed:
                return
            try:
                if self.p.poll() is None:
                    try:
                        self.send("disconnect", {"terminateDebuggee": True})
                    except (OSError, _wb().Problem):
                        pass
            finally:
                self.family.close()
                if self.p.poll() is None:
                    self.p.kill()
                self.p.wait(timeout=5)
                self.closed = True
                record = _wb().read(_wb().record_path(self.id))
                if record.get("actor") == "human":
                    record.update(
                        state="interrupted",
                        finished=_wb().time.time(),
                        familyTerminationConfirmed=True,
                    )
                    _wb().atomic_json(_wb().record_path(self.id), record)
                for stream in (self.p.stdin, self.p.stdout):
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass
                if self.on_closed is not None:
                    try:
                        self.on_closed()
                    except Exception:
                        pass  # A history failure must not prevent process cleanup.
