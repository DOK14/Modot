#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外部官方 CLI 统一常驻暖进程池底座（AGY / WorkBuddy `stream-json` 通用池 + 多引擎统一注册表与内存观测）。

设计边界：
    1. 100% 走各家官方常驻协议（AGY/WorkBuddy `--input-format stream-json --output-format stream-json`，
       Codex `codex app-server --stdio` 在独立模块注册进统一表），绝不触碰任何 OAuth 凭据。
    2. 每个 `(engine_id, conversation_id)` 最多持有一个隔离暖进程，以配置指纹匹配复用；
       任何配置变化、断管、用户停止、归档、删除或空闲超 TTL（默认 10 分钟）均自动回收并清理临时 MCP 配置。
    3. 宿主进程（bin/server.py）统一拥有进程生命周期与可观测状态快照（含实时进程内存占用），
       `atexit` 与服务关闭时全量清理，杜绝孤儿进程与泄漏令牌。
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass, field
import importlib
import json
import os
from pathlib import Path
import queue
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
import uuid

from . import cli_engines as CE
from .core_runtime import mcp_server_command, tool_python

_DEFAULT_IDLE_TTL_SEC = 600.0
_DEFAULT_MAX_SESSIONS = 3
_DEFAULT_REAP_INTERVAL_SEC = 20.0
_HEARTBEAT_INTERVAL_SEC = 2.0
_STDOUT_QUEUE_MAXSIZE = 4096
_MODEL_EFFORT_RE = re.compile(
    r"(?:-(?:none|minimal|low|medium|high|xhigh|max)|\((?:none|minimal|low|medium|high|xhigh|max)\))$",
    re.I,
)


def process_ram_mb(pid: int | None) -> float:
    """轻量读取单个进程常驻内存（MB）；无法读取时返回 0.0。"""
    if not pid or int(pid) <= 0:
        return 0.0
    pid_i = int(pid)
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["ps", "-o", "rss=", "-p", str(pid_i)],
                capture_output=True,
                text=True,
                timeout=1.5,
            )
            if r.returncode == 0 and (r.stdout or "").strip():
                first = r.stdout.strip().splitlines()[0].strip()
                rss_kb = int(first)
                if rss_kb > 0:
                    return round(rss_kb / 1024.0, 1)
        except Exception:
            return 0.0
        return 0.0
    if sys.platform == "win32" or os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_i)
            if not handle:
                return 0.0
            try:
                pmc = _PROCESS_MEMORY_COUNTERS()
                pmc.cb = ctypes.sizeof(pmc)
                if psapi.GetProcessMemoryInfo(handle, ctypes.byref(pmc), pmc.cb):
                    return round(float(pmc.WorkingSetSize) / (1024.0 * 1024.0), 1)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return 0.0
        return 0.0
    try:
        statm = Path(f"/proc/{pid_i}/statm").read_text(encoding="ascii").strip().split()
        if len(statm) >= 2:
            rss_pages = int(statm[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            return round((rss_pages * page_size) / (1024.0 * 1024.0), 1)
    except Exception:
        pass
    return 0.0


class _WarmNotWritten(BrokenPipeError):
    """仅限向 stdin 写入前已确认管道不可用。"""


class _WarmAbortedError(RuntimeError):
    """暖会话在冷启/握手阶段被用户停止或外部中止。"""


class _WinProcessJob:
    """Windows 作业对象（Job Object）：确保暖进程优雅退出或强杀后，所有残留孙进程均被原子清理。"""

    def __init__(self, handle: int) -> None:
        self._handle: int | None = handle
        self._lock = threading.Lock()

    def terminate_and_close(self) -> None:
        with self._lock:
            h = self._handle
            self._handle = None
        if not h:
            return
        try:
            import ctypes
            from ctypes import wintypes

            k32 = ctypes.windll.kernel32
            k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            k32.TerminateJobObject.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            try:
                k32.TerminateJobObject(h, 1)
            finally:
                k32.CloseHandle(h)
        except Exception:
            pass


def _attach_win_job(proc: subprocess.Popen | None) -> _WinProcessJob | None:
    """Windows 下为暖进程绑定独立 Job Object（支持嵌套 Job）；不可用或 mock 进程时安全返回 None。"""
    if not CE.IS_WINDOWS or proc is None:
        return None
    proc_handle = getattr(proc, "_handle", None)
    proc_pid = getattr(proc, "pid", None)
    if not isinstance(proc_pid, int) or proc_pid <= 0:
        return None
    if not isinstance(proc_handle, int) or proc_handle <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_EXTENDED_LIMIT_INFO = 9
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

        k32 = ctypes.windll.kernel32
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        job_h = k32.CreateJobObjectW(None, None)
        if not job_h:
            return None
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = k32.SetInformationJobObject(
            job_h,
            JOB_OBJECT_EXTENDED_LIMIT_INFO,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        ok_assign = bool(ok_set) and bool(k32.AssignProcessToJobObject(job_h, wintypes.HANDLE(proc_handle)))
        if not ok_assign:
            k32.CloseHandle(job_h)
            return None
        return _WinProcessJob(int(job_h))
    except Exception:
        return None


def _snapshot_win_descendants(root_pid: int | None) -> list[int]:
    """Windows 下零子进程采样指定 PID 的全部后代进程 PID，供优雅退出后的兜底回收。"""
    if not CE.IS_WINDOWS or not isinstance(root_pid, int) or root_pid <= 0:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class _PE32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == INVALID_HANDLE_VALUE or not snap:
            return []
        children_map: dict[int, list[int]] = {}
        try:
            pe = _PE32W()
            pe.dwSize = ctypes.sizeof(pe)
            if k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    children_map.setdefault(int(pe.th32ParentProcessID), []).append(int(pe.th32ProcessID))
                    if not k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            k32.CloseHandle(snap)
        out: list[int] = []
        queue_p = list(children_map.get(root_pid, ()))
        seen: set[int] = {root_pid, os.getpid()}
        while queue_p and len(out) < 128:
            cur = queue_p.pop(0)
            if cur in seen or cur <= 0:
                continue
            seen.add(cur)
            out.append(cur)
            for ch in children_map.get(cur, ()):
                if ch not in seen:
                    queue_p.append(ch)
        return out
    except Exception:
        return []


def _reap_process_tree(
    proc: subprocess.Popen | None,
    *,
    win_job: _WinProcessJob | None = None,
    pre_exit_descendants: list[int] | None = None,
) -> None:
    """即使父进程在 `graceful=True` 下先行退出，也彻底清理残留孙进程（POSIX 进程组 / Windows Job Object + 后代兜底）。"""
    pid = getattr(proc, "pid", None) if proc is not None else None
    pid_i = pid if isinstance(pid, int) and pid > 0 else 0

    if proc is not None:
        try:
            if proc.poll() is None:
                CE._kill_process_tree(proc)
        except Exception:
            pass

    if CE.IS_WINDOWS:
        if win_job is not None:
            win_job.terminate_and_close()
        elif pre_exit_descendants:
            for dpid in pre_exit_descendants:
                if not isinstance(dpid, int) or dpid <= 0 or dpid == os.getpid():
                    continue
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(dpid)],
                        capture_output=True,
                        timeout=2.0,
                        creationflags=CE._CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
    elif pid_i and pid_i != os.getpid() and hasattr(os, "killpg"):
        # POSIX 下暖进程均以 `start_new_session=True` 启动（pgid == proc.pid），
        # 父进程已退时按进程组清理所有残留孙进程（如 modot_mcp_server 或后台守护）。
        try:
            os.killpg(pid_i, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


class _WarmSlotReservation:
    """冷启动与握手期间的占位槽位：在持 `self._lock` 时先插入，防止 max_sessions / exclusive_cwd TOCTOU 及停止盲区。"""

    def __init__(
        self,
        *,
        engine_id: str,
        conversation_id: str,
        cwd: str,
        norm_cwd: str,
        model: str,
        external_session_id: str = "",
    ) -> None:
        self.engine_id = engine_id
        self.conversation_id = conversation_id
        self.fingerprint: tuple[Any, ...] = ()
        self.cwd = cwd
        self.norm_cwd = norm_cwd
        self.model = model
        self.external_session_id = str(external_session_id or "")
        self.warm_mcp_token = ""
        self.active_turn_id = ""
        self.cleanup_hooks: list[Callable[[], None]] = []
        self.temp_files: list[Path] = []
        self.proc: subprocess.Popen | None = None
        self._win_job: _WinProcessJob | None = None
        self.session: Any = None
        now = time.monotonic()
        self.created_at = now
        self.last_active_at = now
        self.turns_served = 0
        self.busy = True
        self.closed = False
        self._close_lock = threading.Lock()
        self.abort_event = threading.Event()

    def is_alive(self) -> bool:
        if self.closed:
            return False
        if self.session is not None:
            return bool(self.session.is_alive())
        if self.proc is not None:
            return self.proc.poll() is None
        return True

    def attach_proc(
        self,
        proc: subprocess.Popen,
        *,
        win_job: _WinProcessJob | None = None,
    ) -> bool:
        """Popen 返回后立即绑定进程句柄；若期间已被中止则立刻强杀并返回 False。"""
        with self._close_lock:
            if self.closed or self.abort_event.is_set():
                aborted = True
            else:
                self.proc = proc
                self._win_job = win_job
                aborted = False
        if aborted:
            _reap_process_tree(proc, win_job=win_job, pre_exit_descendants=_snapshot_win_descendants(getattr(proc, "pid", None)))
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
            return False
        return True

    def attach_session(self, sess: Any) -> bool:
        """真实会话对象构建后立即挂接，确保握手阶段 `abort_session` 可直接唤醒并终止。"""
        with self._close_lock:
            if self.closed or self.abort_event.is_set():
                aborted = True
            else:
                self.session = sess
                self.proc = sess.proc
                aborted = False
        if aborted:
            try:
                sess.close(graceful=False)
            except Exception:
                pass
            return False
        return True

    def close(self, *, graceful: bool = False) -> None:
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            self.abort_event.set()
            sess = self.session
            proc = self.proc
            win_job = self._win_job
            self._win_job = None
        if sess is not None:
            try:
                sess.close(graceful=False)
            except Exception:
                pass
        elif proc is not None:
            pre_desc = _snapshot_win_descendants(getattr(proc, "pid", None))
            _reap_process_tree(proc, win_job=win_job, pre_exit_descendants=pre_desc)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass
        elif win_job is not None:
            win_job.terminate_and_close()


def build_agy_warm_command(
    exe_path: str,
    *,
    cwd: str,
    model: str = "",
    effort: str = "",
    permission_mode: str = "workspace",
    resume_session_id: str = "",
    mcp_bridge_cmd: list[str] | None = None,
    mcp_bridge_env: dict[str, str] | None = None,
    temp_files: list[Path] | None = None,
    cleanup_hooks: list[Callable[[], None]] | None = None,
    extra_read_dirs: list[str] | None = None,
) -> list[str]:
    """构造官方 AGY `stream-json` 长连接启动参数（注意：不可携带 `-p`，每轮消息经 stdin NDJSON 写入）。"""
    argv = [
        exe_path,
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--no-server",
    ]
    if resume_session_id:
        argv.extend(["--conversation", resume_session_id])
    m_clean = (model or "").strip()
    if m_clean:
        argv.extend(["--model", m_clean])
    model_has_effort = bool(_MODEL_EFFORT_RE.search(m_clean) or "orchestrator" in m_clean.lower())
    ef_clean = (effort or "").strip().lower()
    if ef_clean in {"none", "low", "medium", "high", "xhigh", "max"} and not model_has_effort:
        argv.extend(["--effort", ef_clean])

    pm = str(permission_mode or "workspace").lower()
    if pm == "readonly":
        argv.extend(["--mode", "plan", "--sandbox"])
    elif pm == "ask":
        argv.append("--sandbox")
    elif pm in {"workspace", "auto"}:
        # 「帮我批准」映射为官方 `--mode auto --sandbox`，允许沙箱内常规命令执行而不被无头模式直接拒掉
        argv.extend(["--mode", "auto", "--sandbox"])
    elif pm == "full":
        argv.append("--dangerously-skip-permissions")

    if mcp_bridge_cmd and cwd:
        hook = CE._prepare_agy_workspace_mcp(cwd, mcp_bridge_cmd, mcp_bridge_env)
        if hook is not None and cleanup_hooks is not None:
            cleanup_hooks.append(hook)

    # Git Worktree 场景下放行主仓库 `.git` 目录，确保沙箱内 git 命令正常
    from .engines.acp_base import _resolve_worktree_common_git_dir
    common_git = _resolve_worktree_common_git_dir(cwd)
    if common_git is not None:
        argv.extend(["--add-dir", str(common_git)])
    for extra_d in (extra_read_dirs or ()):
        try:
            ed_path = Path(extra_d).resolve()
            if ed_path.is_dir():
                argv.extend(["--add-dir", str(ed_path)])
        except OSError:
            pass
    if mcp_bridge_cmd and pm != "full":
        sf = Path(tempfile.gettempdir()) / f"modot-agy-warm-settings-{uuid.uuid4().hex[:12]}.json"
        sf.write_text(json.dumps({"permissions": {"allow": ["mcp(modot/*)"]}}, ensure_ascii=False), encoding="utf-8")
        if temp_files is not None:
            temp_files.append(sf)
        argv.extend(["--settings", str(sf)])
    return CE._wrap_windows_argv(argv)


def _engine_adapter(engine_id: str) -> CE.CliEngineAdapter | None:
    return CE._ADAPTERS.get(str(engine_id or "").strip().lower())


def _append_temp_mcp_and_dirs(
    argv: list[str],
    *,
    prefix: str,
    pm: str,
    mcp_bridge_cmd: list[str] | None,
    mcp_bridge_env: dict[str, str] | None,
    temp_files: list[Path] | None,
    extra_read_dirs: list[str] | None,
) -> None:
    if mcp_bridge_cmd:
        mcp_cfg = {
            "mcpServers": {
                "modot": {
                    "command": mcp_bridge_cmd[0],
                    "args": list(mcp_bridge_cmd[1:]),
                    "env": dict(mcp_bridge_env or {}),
                }
            }
        }
        tf = Path(tempfile.gettempdir()) / f"{prefix}{uuid.uuid4().hex[:12]}.json"
        tf.write_text(json.dumps(mcp_cfg, ensure_ascii=False), encoding="utf-8")
        if temp_files is not None:
            temp_files.append(tf)
        argv.extend(["--mcp-config", str(tf), "--strict-mcp-config"])
        if pm != "full":
            argv.extend(["--allowedTools", "mcp__modot__*"])
    for extra_d in (extra_read_dirs or ()):
        try:
            ed_path = Path(extra_d).resolve()
            if ed_path.is_dir():
                argv.extend(["--add-dir", str(ed_path)])
        except OSError:
            pass


def build_workbuddy_warm_command(
    exe_path: str,
    *,
    cwd: str,
    model: str = "",
    effort: str = "",
    permission_mode: str = "workspace",
    resume_session_id: str = "",
    mcp_bridge_cmd: list[str] | None = None,
    mcp_bridge_env: dict[str, str] | None = None,
    temp_files: list[Path] | None = None,
    cleanup_hooks: list[Callable[[], None]] | None = None,
    extra_read_dirs: list[str] | None = None,
) -> list[str]:
    """构造官方 WorkBuddy / CodeBuddy `stream-json` 长连接启动参数（实测二轮首包 0.03s，独立临时 MCP 配置不锁目录）。"""
    argv = [
        exe_path, "--print", "--input-format", "stream-json",
        "--output-format", "stream-json", "--verbose", "--include-partial-messages",
    ]
    if resume_session_id:
        argv.extend(["--resume", resume_session_id])
    m_clean = (model or "").strip()
    if m_clean and m_clean.lower() not in {"default", "default-model"}:
        argv.extend(["--model", m_clean])
    ef_clean = (effort or "").strip().lower()
    if ef_clean in {"minimal", "low", "medium", "high", "xhigh", "max"}:
        argv.extend(["--effort", ef_clean])
    pm = str(permission_mode or "workspace").lower()
    if pm == "readonly":
        argv.extend(["--permission-mode", "plan"])
    elif pm == "ask":
        argv.extend(["--permission-mode", "default"])
    elif pm in {"workspace", "auto"}:
        argv.extend(["--permission-mode", "auto"])
    elif pm == "full":
        argv.extend(["--permission-mode", "bypassPermissions", "-y"])
    _append_temp_mcp_and_dirs(
        argv, prefix="modot-wb-warm-mcp-", pm=pm, mcp_bridge_cmd=mcp_bridge_cmd,
        mcp_bridge_env=mcp_bridge_env, temp_files=temp_files, extra_read_dirs=extra_read_dirs,
    )
    return CE._wrap_windows_argv(argv)


def build_claude_warm_command(
    exe_path: str,
    *,
    cwd: str,
    model: str = "",
    effort: str = "",
    permission_mode: str = "workspace",
    resume_session_id: str = "",
    mcp_bridge_cmd: list[str] | None = None,
    mcp_bridge_env: dict[str, str] | None = None,
    temp_files: list[Path] | None = None,
    cleanup_hooks: list[Callable[[], None]] | None = None,
    extra_read_dirs: list[str] | None = None,
) -> list[str]:
    """构造官方 Claude Code `stream-json` 长连接启动参数（独立临时 MCP 配置，不污染工作区）。"""
    argv = [
        exe_path, "--print", "--input-format", "stream-json",
        "--output-format", "stream-json", "--verbose", "--include-partial-messages",
    ]
    if resume_session_id:
        argv.extend(["--resume", resume_session_id])
    m_clean = (model or "").strip()
    if m_clean and m_clean.lower() not in {"default", "default-model"}:
        argv.extend(["--model", m_clean])
    ef_clean = (effort or "").strip().lower()
    if ef_clean in {"low", "medium", "high", "xhigh", "max"}:
        argv.extend(["--effort", ef_clean])
    pm = str(permission_mode or "workspace").lower()
    if pm == "readonly":
        argv.extend(["--permission-mode", "plan"])
    elif pm == "ask":
        argv.extend(["--permission-mode", "default"])
    elif pm in {"workspace", "auto"}:
        argv.extend(["--permission-mode", "auto"])
    elif pm == "full":
        argv.extend(["--permission-mode", "bypassPermissions", "--dangerously-skip-permissions"])
    _append_temp_mcp_and_dirs(
        argv, prefix="modot-claude-warm-mcp-", pm=pm, mcp_bridge_cmd=mcp_bridge_cmd,
        mcp_bridge_env=mcp_bridge_env, temp_files=temp_files, extra_read_dirs=extra_read_dirs,
    )
    return CE._wrap_windows_argv(argv)


def _parse_json_line(raw_line: str) -> dict[str, Any] | None:
    s = (raw_line or "").strip()
    if not s or not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _extract_agy_session_id(raw_line: str) -> str:
    obj = _parse_json_line(raw_line)
    if obj is None:
        return ""
    sid = obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id")
    if not sid and isinstance(obj.get("result"), dict):
        sid = obj["result"].get("conversation_id") or obj["result"].get("conversationId")
    if not sid and isinstance(obj.get("step_update"), dict):
        sid = obj["step_update"].get("conversation_id")
    return str(sid or "").strip()


def _extract_workbuddy_session_id(raw_line: str) -> str:
    obj = _parse_json_line(raw_line)
    return str((obj.get("session_id") or obj.get("sessionId") or "") if obj is not None else "").strip()


@dataclass(frozen=True)
class WarmStreamSpec:
    engine_id: str
    build_command: Callable[..., list[str]]
    format_turn_payload: Callable[[str], str]
    extract_session_id: Callable[[str], str]
    env_ttl_key: str
    env_max_key: str
    default_max_sessions: int = _DEFAULT_MAX_SESSIONS
    exclusive_cwd: bool = False
    extra_env: dict[str, str] = field(default_factory=dict)


AGY_WARM_SPEC = WarmStreamSpec(
    engine_id=CE.AgyAdapter.engine_id, build_command=build_agy_warm_command,
    format_turn_payload=lambda prompt: json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n",
    extract_session_id=_extract_agy_session_id,
    env_ttl_key="MODOT_AGY_WARM_TTL_SEC", env_max_key="MODOT_AGY_WARM_MAX_SESSIONS",
    default_max_sessions=3, exclusive_cwd=True,
)
WORKBUDDY_WARM_SPEC = WarmStreamSpec(
    engine_id=CE.WorkBuddyAdapter.engine_id, build_command=build_workbuddy_warm_command,
    format_turn_payload=lambda prompt: json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n",
    extract_session_id=_extract_workbuddy_session_id,
    env_ttl_key="MODOT_WORKBUDDY_WARM_TTL_SEC", env_max_key="MODOT_WORKBUDDY_WARM_MAX_SESSIONS",
    default_max_sessions=3, exclusive_cwd=False, extra_env={"CODEBUDDY_SKIP_GIT_BASH_CHECK": "1"},
)
CLAUDE_WARM_SPEC = WarmStreamSpec(
    engine_id=CE.ClaudeAdapter.engine_id, build_command=build_claude_warm_command,
    format_turn_payload=lambda prompt: json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}, ensure_ascii=False) + "\n",
    extract_session_id=_extract_workbuddy_session_id,
    env_ttl_key="MODOT_CLAUDE_WARM_TTL_SEC", env_max_key="MODOT_CLAUDE_WARM_MAX_SESSIONS",
    default_max_sessions=3, exclusive_cwd=False,
)


def _warm_mcp_env(conversation_id: str, run_id: str, endpoint: str, token: str, groups: list[str]) -> dict[str, str]:
    return {
        "PYTHONPATH": CE._modot_pythonpath(),
        "MODOT_MCP_URL": endpoint,
        "MODOT_MCP_TOKEN": token,
        "MODOT_CONVERSATION_ID": conversation_id,
        "MODOT_RUN_ID": run_id,
        "MODOT_MCP_GROUPS": ",".join(groups),
    }


class StreamJsonWarmSession:
    """单个会话绑定的 stream-json 常驻子进程及其 MCP 配置/令牌生命周期。"""

    def __init__(
        self,
        *,
        engine_id: str,
        conversation_id: str,
        fingerprint: tuple[Any, ...],
        cwd: str,
        model: str,
        proc: subprocess.Popen,
        warm_mcp_token: str,
        cleanup_hooks: list[Callable[[], None]],
        temp_files: list[Path],
        format_turn_payload: Callable[[str], str],
        external_session_id: str = "",
        abort_event: threading.Event | None = None,
        win_job: _WinProcessJob | None = None,
    ) -> None:
        self.engine_id = engine_id
        self.conversation_id = conversation_id
        self.fingerprint = fingerprint
        self.cwd = cwd
        self.model = model
        self.norm_cwd = CE._norm_dir(cwd) if cwd else ""
        self.proc = proc
        self._win_job = win_job if win_job is not None else _attach_win_job(proc)
        self.warm_mcp_token = warm_mcp_token
        self.cleanup_hooks = list(cleanup_hooks)
        self.temp_files = list(temp_files)
        self._format_turn_payload = format_turn_payload
        self.external_session_id = str(external_session_id or "")
        now = time.monotonic()
        self.created_at = now
        self.last_active_at = now
        self.turns_served = 0
        self.busy = False
        self.closed = False
        self._close_lock = threading.Lock()
        self.abort_event = abort_event if abort_event is not None else threading.Event()
        self.stdout_queue: queue.Queue[str | None] = queue.Queue(maxsize=_STDOUT_QUEUE_MAXSIZE)
        self.stderr_tail: list[str] = []
        self._t_out = threading.Thread(
            target=self._pump_stdout,
            name=f"{engine_id}-warm-out-{conversation_id[:16]}",
            daemon=True,
        )
        self._t_err = threading.Thread(
            target=self._pump_stderr,
            name=f"{engine_id}-warm-err-{conversation_id[:16]}",
            daemon=True,
        )
        self._t_out.start()
        self._t_err.start()

    def _pump_stdout(self) -> None:
        try:
            if self.proc.stdout is not None:
                for raw in self.proc.stdout:
                    while not self.closed:
                        try:
                            self.stdout_queue.put(raw, timeout=0.25)
                            break
                        except queue.Full:
                            continue
                    if self.closed:
                        break
        except Exception:
            pass
        finally:
            try:
                self.stdout_queue.put_nowait(None)
            except queue.Full:
                try:
                    self.stdout_queue.get_nowait()
                    self.stdout_queue.put_nowait(None)
                except Exception:
                    pass

    def _pump_stderr(self) -> None:
        try:
            if self.proc.stderr is not None:
                for raw in self.proc.stderr:
                    s = raw.rstrip("\r\n")
                    if s:
                        self.stderr_tail.append(s)
                        if len(self.stderr_tail) > 120:
                            del self.stderr_tail[:40]
        except Exception:
            pass

    def is_alive(self) -> bool:
        return (not self.closed) and (self.proc.poll() is None)

    def prepare_mcp_reuse(self, run_id: str, endpoint: str, groups: list[str]) -> None:
        # 暖令牌与进程共存，工作区配置只在轮次运行时占用。等待期间不持池锁或关闭锁，
        # 以便同目录的单次任务能先退出，也允许 abort_session 唤醒本轮。
        from .engines.agy import OverlayWaitStopped, overlay_wait_controls

        adapter = _engine_adapter(self.engine_id)
        if adapter is None:
            return
        env = _warm_mcp_env(self.conversation_id, run_id, endpoint, self.warm_mcp_token, groups)
        try:
            with overlay_wait_controls(self.abort_event.is_set):
                hook = adapter.prepare_workspace_mcp(self.cwd, mcp_server_command(), env)
        except OverlayWaitStopped as exc:
            raise _WarmAbortedError(str(exc)) from exc
        if hook is not None:
            with self._close_lock:
                if not self.closed:
                    self.cleanup_hooks.append(hook)
                    return
            # 租约刚获取就与 close 交错，不能挂到已关闭会话上。
            hook()
            raise _WarmAbortedError(f"{self.engine_id} warm reuse aborted")

    prepare_agy_reuse = prepare_mcp_reuse

    def finish_turn_overlay(self) -> None:
        # cleanup_hooks 仅含本轮工作区覆盖，--settings 临时文件仍随进程保留。
        with self._close_lock:
            if not self.closed:
                for hook in reversed(self.cleanup_hooks):
                    hook()
                self.cleanup_hooks.clear()

    finish_agy_turn = finish_turn_overlay

    def drain_stale_output(self) -> None:
        """新一轮写入前排空队列里可能残留的空行，防止脏数据串轮。"""
        while True:
            try:
                item = self.stdout_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self.stdout_queue.put(None)
                break

    def write_turn(self, prompt: str) -> None:
        if self.closed or self.proc.stdin is None or self.proc.poll() is not None:
            raise _WarmNotWritten(f"{self.engine_id} warm process is not writable")
        payload = self._format_turn_payload(prompt)
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()

    def close(self, *, graceful: bool = False) -> None:
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
            self.abort_event.set()
            pre_desc = _snapshot_win_descendants(getattr(self.proc, "pid", None)) if self._win_job is None else []
            try:
                if graceful and self.proc.poll() is None and self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except OSError:
                        pass
                    try:
                        self.proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        pass
                # 即使 graceful=True 且父 CLI 已先退出，也要按进程组 / Windows Job 清理残留孙进程
                _reap_process_tree(self.proc, win_job=self._win_job, pre_exit_descendants=pre_desc)
                self._win_job = None
            finally:
                if self.proc.stdin is not None:
                    try:
                        self.proc.stdin.close()
                    except OSError:
                        pass
                self._t_out.join(timeout=0.3)
                self._t_err.join(timeout=0.2)
                if self.proc.stdout is not None and not self._t_out.is_alive():
                    try:
                        self.proc.stdout.close()
                    except OSError:
                        pass
                if self.proc.stderr is not None and not self._t_err.is_alive():
                    try:
                        self.proc.stderr.close()
                    except OSError:
                        pass
                if self.warm_mcp_token:
                    try:
                        CE.revoke_mcp_session_token(self.warm_mcp_token)
                    except Exception:
                        pass
                for hook in reversed(self.cleanup_hooks):
                    try:
                        hook()
                    except Exception:
                        pass
                for tf in self.temp_files:
                    try:
                        tf.unlink(missing_ok=True)
                    except OSError:
                        pass
                try:
                    while True:
                        self.stdout_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self.stdout_queue.put_nowait(None)
                except queue.Full:
                    pass


class StreamJsonWarmPool:
    """宿主机进程级通用 stream-json 常驻暖进程池（按 conversationId 单写、按 LRU 与空闲 TTL 自动回收）。"""

    def __init__(
        self,
        spec: WarmStreamSpec,
        *,
        ttl_sec: float | None = None,
        max_sessions: int | None = None,
        reap_interval_sec: float | None = None,
    ) -> None:
        self.spec = spec
        self.engine_id = spec.engine_id
        self._ttl_override = ttl_sec
        self._max_override = max_sessions
        self._reap_interval = float(reap_interval_sec if reap_interval_sec is not None else _DEFAULT_REAP_INTERVAL_SEC)
        self._lock = threading.Lock()
        self._sessions: dict[str, StreamJsonWarmSession | _WarmSlotReservation] = {}
        self._conv_locks: dict[str, threading.Lock] = {}
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    @property
    def ttl_sec(self) -> float:
        if self._ttl_override is not None:
            return max(0.2, float(self._ttl_override))
        try:
            return max(5.0, float(os.environ.get(self.spec.env_ttl_key) or _DEFAULT_IDLE_TTL_SEC))
        except ValueError:
            return _DEFAULT_IDLE_TTL_SEC

    @property
    def max_sessions(self) -> int:
        if self._max_override is not None:
            return max(1, int(self._max_override))
        try:
            return max(1, int(os.environ.get(self.spec.env_max_key) or self.spec.default_max_sessions))
        except ValueError:
            return self.spec.default_max_sessions

    def _conv_lock(self, conversation_id: str) -> threading.Lock:
        with self._lock:
            lk = self._conv_locks.get(conversation_id)
            if lk is None:
                lk = threading.Lock()
                self._conv_locks[conversation_id] = lk
            return lk

    def _ensure_reaper(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()
        t = threading.Thread(target=self._reaper_loop, name=f"{self.engine_id}-warm-reaper", daemon=True)
        self._reaper_thread = t
        t.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(timeout=max(0.1, self._reap_interval)):
            try:
                self.reap_idle()
            except Exception:
                pass

    def reap_idle(self) -> int:
        now = time.monotonic()
        ttl = self.ttl_sec
        to_close: list[StreamJsonWarmSession] = []
        with self._lock:
            for cid, sess in list(self._sessions.items()):
                if sess.busy:
                    continue
                if (not sess.is_alive()) or ((now - sess.last_active_at) >= ttl):
                    self._sessions.pop(cid, None)
                    to_close.append(sess)
        for sess in to_close:
            try:
                sess.close(graceful=True)
            except Exception:
                pass
        return len(to_close)

    def _spawn_session(
        self,
        *,
        conversation_id: str,
        run_id: str,
        fingerprint: tuple[Any, ...],
        exe: str,
        cwd: str,
        model: str,
        effort: str,
        permission_mode: str,
        resume_session_id: str,
        mcp_endpoint: str,
        mcp_groups: list[str],
        extra_read_dirs: list[str],
        reservation: _WarmSlotReservation | None = None,
    ) -> StreamJsonWarmSession:
        if reservation is not None and (reservation.abort_event.is_set() or reservation.closed):
            raise _WarmAbortedError(f"{self.engine_id} warm spawn aborted before Popen")
        warm_token = ""
        mcp_cmd: list[str] | None = None
        mcp_env: dict[str, str] | None = None
        if mcp_endpoint and mcp_groups:
            warm_token = CE.issue_run_mcp_token(
                conversation_id,
                run_id=run_id,
                groups=mcp_groups,
                permission_mode=permission_mode,
                persistent=True,
            )
            mcp_cmd = mcp_server_command()
            mcp_env = _warm_mcp_env(conversation_id, run_id, mcp_endpoint, warm_token, mcp_groups)

        temp_files: list[Path] = []
        cleanup_hooks: list[Callable[[], None]] = []
        win_job: _WinProcessJob | None = None
        from .engines.agy import OverlayWaitStopped, overlay_wait_controls
        try:
            with overlay_wait_controls(reservation.abort_event.is_set if reservation else None):
                argv = self.spec.build_command(
                    exe,
                    cwd=cwd,
                    model=model,
                    effort=effort,
                    permission_mode=permission_mode,
                    resume_session_id=resume_session_id,
                    mcp_bridge_cmd=mcp_cmd,
                    mcp_bridge_env=mcp_env,
                    temp_files=temp_files,
                    cleanup_hooks=cleanup_hooks,
                    extra_read_dirs=extra_read_dirs,
                )
            if reservation is not None:
                reservation.cleanup_hooks = list(cleanup_hooks)
                reservation.temp_files = list(temp_files)
                if reservation.abort_event.is_set() or reservation.closed:
                    raise _WarmAbortedError(f"{self.engine_id} warm spawn aborted before Popen")
            extra = dict(self.spec.extra_env)
            extra["MODOT_CONVERSATION_ID"] = conversation_id
            env = CE.ensure_subprocess_env(exe, extra_env=extra)
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                start_new_session=(not CE.IS_WINDOWS),
                creationflags=CE._CREATE_NO_WINDOW,
            )
            win_job = _attach_win_job(proc)
            if reservation is not None and not reservation.attach_proc(proc, win_job=win_job):
                win_job = None
                raise _WarmAbortedError(f"{self.engine_id} warm spawn aborted after Popen")
        except Exception as exc:
            if win_job is not None:
                win_job.terminate_and_close()
            if warm_token:
                CE.revoke_mcp_session_token(warm_token)
            for hook in reversed(cleanup_hooks):
                try:
                    hook()
                except Exception:
                    pass
            for tf in temp_files:
                try:
                    tf.unlink(missing_ok=True)
                except OSError:
                    pass
            if isinstance(exc, OverlayWaitStopped):
                raise _WarmAbortedError(str(exc)) from exc
            raise

        sess = StreamJsonWarmSession(
            engine_id=self.engine_id,
            conversation_id=conversation_id,
            fingerprint=fingerprint,
            cwd=cwd,
            model=model,
            proc=proc,
            warm_mcp_token=warm_token,
            cleanup_hooks=cleanup_hooks,
            temp_files=temp_files,
            format_turn_payload=self.spec.format_turn_payload,
            external_session_id=resume_session_id,
            abort_event=(reservation.abort_event if reservation is not None else None),
            win_job=win_job,
        )
        if reservation is not None and not reservation.attach_session(sess):
            raise _WarmAbortedError(f"{self.engine_id} warm spawn aborted")
        return sess

    def _acquire_or_prepare(
        self,
        *,
        conversation_id: str,
        run_id: str,
        fingerprint: tuple[Any, ...],
        cwd: str,
        norm_cwd: str,
        model: str,
        resume_session_id: str,
        permission_mode: str,
        mcp_groups: list[str],
    ) -> tuple[StreamJsonWarmSession | None, _WarmSlotReservation | None, list[StreamJsonWarmSession | _WarmSlotReservation], str]:
        to_close: list[StreamJsonWarmSession | _WarmSlotReservation] = []
        with self._lock:
            existing = self._sessions.get(conversation_id)
            if existing is not None:
                sid_ok = (
                    isinstance(existing, StreamJsonWarmSession)
                    and (
                        (bool(resume_session_id) and existing.external_session_id == resume_session_id)
                        or ((not resume_session_id) and existing.turns_served == 0)
                    )
                )
                if isinstance(existing, StreamJsonWarmSession) and existing.is_alive() and existing.fingerprint == fingerprint and sid_ok:
                    existing.busy = True
                    existing.abort_event.clear()
                    existing.last_active_at = time.monotonic()
                    existing.drain_stale_output()
                    if existing.warm_mcp_token:
                        CE.update_mcp_token_run_id(
                            existing.warm_mcp_token,
                            run_id=run_id,
                            permission_mode=permission_mode,
                            groups=mcp_groups,
                        )
                    return existing, None, [], ""
                self._sessions.pop(conversation_id, None)
                to_close.append(existing)

            if self.spec.exclusive_cwd and norm_cwd:
                for other_cid, other in list(self._sessions.items()):
                    if other_cid != conversation_id and other.norm_cwd == norm_cwd:
                        if other.busy:
                            return None, None, to_close, "cwd_busy"
                        self._sessions.pop(other_cid, None)
                        to_close.append(other)

            limit = self.max_sessions
            while len(self._sessions) >= limit:
                idle_cands = [s for s in self._sessions.values() if not s.busy]
                if not idle_cands:
                    return None, None, to_close, "pool_full"
                victim = min(idle_cands, key=lambda s: s.last_active_at)
                self._sessions.pop(victim.conversation_id, None)
                to_close.append(victim)

            # 持锁原子占位，防止并发冷启绕过 max_sessions / exclusive_cwd 并消除启动期 abort 盲区
            reservation = _WarmSlotReservation(
                engine_id=self.engine_id,
                conversation_id=conversation_id,
                cwd=cwd,
                norm_cwd=norm_cwd,
                model=model,
                external_session_id=resume_session_id,
            )
            self._sessions[conversation_id] = reservation
            self._ensure_reaper()

        return None, reservation, to_close, ""

    def run_turn_stream(
        self,
        *,
        conversation_id: str,
        run_id: str,
        prompt: str,
        cwd: str,
        exe: str,
        model: str = "",
        effort: str = "",
        permission_mode: str = "workspace",
        resume_session_id: str = "",
        mcp_endpoint: str = "",
        mcp_groups: list[str] | None = None,
        extra_read_dirs: list[str] | None = None,
        _on_submitted: Callable[[], None] | None = None,
    ) -> Iterator[str]:
        cid = str(conversation_id or "").strip()
        if not cid:
            yield json.dumps(
                {"_modot_warm": True, "fallback": "missing_conversation_id", "submitted": False, "safeFallback": True},
                ensure_ascii=False,
            )
            return

        adapter = _engine_adapter(self.engine_id)
        caps = adapter.capabilities if adapter is not None else CE.EngineCapabilities()
        cwd_str = CE._canonical_cwd(cwd)
        norm_cwd = CE._norm_dir(cwd_str) if cwd_str else ""
        eff_model = str(model or "").strip()
        eff_effort = str(effort or "").strip()
        pm = str(permission_mode or "workspace").strip().lower()
        groups = sorted({str(g).strip() for g in (mcp_groups or ()) if str(g).strip()})
        extras = [CE._canonical_cwd(d) for d in (extra_read_dirs or ()) if str(d or "").strip()]
        fingerprint = (exe, cwd_str, eff_model, eff_effort, pm, tuple(groups), tuple(extras))
        if groups and (adapter is None or caps.warm_pool_mcp_fingerprint):
            fingerprint += (str(mcp_endpoint or "").strip(),)

        conv_lock = self._conv_lock(cid)
        conv_lock.acquire()
        sess: StreamJsonWarmSession | None = None
        reservation: _WarmSlotReservation | None = None
        completed_cleanly = False
        try:
            sess, reservation, to_close, fallback_reason = self._acquire_or_prepare(
                conversation_id=cid,
                run_id=run_id,
                fingerprint=fingerprint,
                cwd=cwd_str,
                norm_cwd=norm_cwd,
                model=eff_model,
                resume_session_id=resume_session_id,
                permission_mode=pm,
                mcp_groups=groups,
            )
            for old in to_close:
                try:
                    old.close(graceful=True)
                except Exception:
                    pass

            if fallback_reason:
                yield json.dumps(
                    {"_modot_warm": True, "fallback": fallback_reason, "submitted": False, "safeFallback": True},
                    ensure_ascii=False,
                )
                return

            warm_hit = sess is not None
            try:
                if sess is not None:
                    if caps.warm_pool_refresh_mcp_token and sess.warm_mcp_token:
                        sess.prepare_mcp_reuse(run_id, mcp_endpoint, groups)
                else:
                    sess = self._spawn_session(
                        conversation_id=cid,
                        run_id=run_id,
                        fingerprint=fingerprint,
                        exe=exe,
                        cwd=cwd_str,
                        model=eff_model,
                        effort=eff_effort,
                        permission_mode=pm,
                        resume_session_id=resume_session_id,
                        mcp_endpoint=mcp_endpoint,
                        mcp_groups=groups,
                        extra_read_dirs=extras,
                        reservation=reservation,
                    )
            except _WarmAbortedError:
                yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                return
            except Exception as exc:
                yield json.dumps(
                    {
                        "_modot_warm": True,
                        "fallback": f"{self.engine_id}_warm_spawn:{str(exc)[:180]}",
                        "submitted": False,
                        "safeFallback": True,
                    },
                    ensure_ascii=False,
                )
                return
            if not warm_hit:
                sess.busy = True
                with self._lock:
                    if reservation is not None and (self._sessions.get(cid) is not reservation or reservation.abort_event.is_set()):
                        aborted_mid = True
                    else:
                        self._sessions[cid] = sess
                        self._ensure_reaper()
                        aborted_mid = False
                if aborted_mid:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return

            if sess.abort_event.is_set():
                yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                return

            def _notify_submitted() -> None:
                if _on_submitted is not None:
                    try:
                        _on_submitted()
                    except Exception:
                        pass

            # 若冷启进程在写入提示前已意外退出，可确证提示从未投递，安全降级单次执行
            if not warm_hit and not sess.is_alive():
                yield json.dumps(
                    {
                        "_modot_warm": True,
                        "fallback": f"{self.engine_id}_warm_exited_before_submit",
                        "submitted": False,
                        "safeFallback": True,
                    },
                    ensure_ascii=False,
                )
                return

            try:
                if not warm_hit:
                    _notify_submitted()
                sess.write_turn(prompt)
                if warm_hit:
                    _notify_submitted()
            except OSError as exc:
                # 写入或 flush 抛错后进程退出，也不能证明它没有收到提示。
                if not warm_hit or not isinstance(exc, _WarmNotWritten):
                    _notify_submitted()
                    raise
                broken = sess
                respawn_resv = _WarmSlotReservation(
                    engine_id=self.engine_id,
                    conversation_id=cid,
                    cwd=cwd_str,
                    norm_cwd=norm_cwd,
                    model=eff_model,
                    external_session_id=resume_session_id or broken.external_session_id,
                )
                with self._lock:
                    if broken.abort_event.is_set():
                        self._sessions.pop(cid, None)
                        respawn_aborted = True
                    else:
                        self._sessions[cid] = respawn_resv
                        respawn_aborted = False
                broken.close(graceful=False)
                sess = None
                reservation = respawn_resv
                if respawn_aborted:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                warm_hit = False
                try:
                    sess = self._spawn_session(
                        conversation_id=cid,
                        run_id=run_id,
                        fingerprint=fingerprint,
                        exe=exe,
                        cwd=cwd_str,
                        model=eff_model,
                        effort=eff_effort,
                        permission_mode=pm,
                        resume_session_id=resume_session_id or broken.external_session_id,
                        mcp_endpoint=mcp_endpoint,
                        mcp_groups=groups,
                        extra_read_dirs=extras,
                        reservation=respawn_resv,
                    )
                except _WarmAbortedError:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                except Exception as exc:
                    yield json.dumps(
                        {
                            "_modot_warm": True,
                            "fallback": f"{self.engine_id}_warm_respawn:{str(exc)[:180]}",
                            "submitted": False,
                            "safeFallback": True,
                        },
                        ensure_ascii=False,
                    )
                    return
                sess.busy = True
                with self._lock:
                    if self._sessions.get(cid) is not respawn_resv or respawn_resv.abort_event.is_set():
                        aborted_respawn = True
                    else:
                        self._sessions[cid] = sess
                        self._ensure_reaper()
                        aborted_respawn = False
                if aborted_respawn:
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                if not sess.is_alive():
                    yield json.dumps(
                        {
                            "_modot_warm": True,
                            "fallback": f"{self.engine_id}_warm_exited_before_submit",
                            "submitted": False,
                            "safeFallback": True,
                        },
                        ensure_ascii=False,
                    )
                    return
                _notify_submitted()
                sess.write_turn(prompt)

            yield json.dumps(
                {
                    "_modot_warm": True,
                    "engineId": self.engine_id,
                    "warmHit": warm_hit,
                    "pid": sess.proc.pid,
                    "turnsServed": sess.turns_served,
                    "submitted": True,
                },
                ensure_ascii=False,
            )

            last_emit_at = time.monotonic()
            while True:
                if sess.abort_event.is_set():
                    yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                    return
                try:
                    raw = sess.stdout_queue.get(timeout=0.25)
                except queue.Empty:
                    if sess.abort_event.is_set():
                        yield json.dumps({"_modot_warm_end": True, "aborted": True}, ensure_ascii=False)
                        return
                    if sess.proc.poll() is not None and sess.stdout_queue.empty():
                        yield json.dumps(
                            {
                                "_modot_warm_end": True,
                                "eof": True,
                                "exitCode": sess.proc.returncode,
                                "stderr": sess.stderr_tail[-8:],
                            },
                            ensure_ascii=False,
                        )
                        return
                    now_hb = time.monotonic()
                    if (now_hb - last_emit_at) >= _HEARTBEAT_INTERVAL_SEC:
                        last_emit_at = now_hb
                        yield '{"_modot_warm_ping":true}'
                    continue

                if raw is None:
                    yield json.dumps(
                        {
                            "_modot_warm_end": True,
                            "eof": True,
                            "exitCode": sess.proc.returncode,
                            "stderr": sess.stderr_tail[-8:],
                        },
                        ensure_ascii=False,
                    )
                    return

                line = raw.rstrip("\r\n")
                if not line:
                    continue
                found_sid = self.spec.extract_session_id(line)
                if found_sid:
                    sess.external_session_id = found_sid
                last_emit_at = time.monotonic()
                yield line

                is_term, is_term_err = CE._parse_terminal_result(self.engine_id, line)
                if is_term:
                    sess.turns_served += 1
                    sess.last_active_at = time.monotonic()
                    is_auth_fail = (
                        bool(is_term_err)
                        and caps.check_auth_error_on_stream_line
                        and adapter is not None
                        and adapter.is_auth_error_text(line)
                    )
                    if is_auth_fail:
                        # 鉴权 401 失效时立即驱逐旧暖进程并刷新探测缓存，避免旧进程持续复用失效会话
                        completed_cleanly = False
                        adapter.record_auth_failure(line)
                        CE.invalidate_engine_probe_cache(self.engine_id)
                    elif is_term_err and not sess.external_session_id:
                        completed_cleanly = False
                    else:
                        if caps.has_session_mcp_overlay:
                            sess.finish_turn_overlay()
                        completed_cleanly = True
                        if not is_term_err and caps.check_auth_error_on_stream_line and adapter is not None:
                            adapter.clear_auth_failure()
                    yield json.dumps(
                        {
                            "_modot_warm_end": True,
                            "ok": not is_term_err,
                            "externalSessionId": sess.external_session_id,
                        },
                        ensure_ascii=False,
                    )
                    return
        finally:
            if sess is not None:
                if completed_cleanly and sess.is_alive() and not sess.abort_event.is_set():
                    with self._lock:
                        sess.busy = False
                        sess.last_active_at = time.monotonic()
                else:
                    with self._lock:
                        if self._sessions.get(cid) in (sess, reservation):
                            self._sessions.pop(cid, None)
                    try:
                        sess.close(graceful=False)
                    except Exception:
                        pass
            elif reservation is not None:
                with self._lock:
                    if self._sessions.get(cid) is reservation:
                        self._sessions.pop(cid, None)
                try:
                    reservation.close(graceful=False)
                except Exception:
                    pass
            conv_lock.release()

    def abort_session(self, conversation_id: str) -> bool:
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            sess = self._sessions.pop(cid, None)
        if sess is None:
            return False
        sess.close(graceful=False)
        return True

    def close_session(self, conversation_id: str, *, graceful: bool = True) -> bool:
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        with self._lock:
            sess = self._sessions.pop(cid, None)
        if sess is None:
            return False
        sess.close(graceful=(graceful and not sess.busy))
        return True

    def release_all(self, *, idle_only: bool = False) -> int:
        released, _ = self.release_with_stats(idle_only=idle_only)
        return released

    def release_with_stats(self, *, idle_only: bool = True) -> tuple[int, int]:
        """释放暖进程并返回 (released_count, skipped_busy_count)；默认仅释放空闲进程，绝不误杀运行中任务。"""
        to_close: list[StreamJsonWarmSession] = []
        skipped_busy = 0
        with self._lock:
            for cid, sess in list(self._sessions.items()):
                if idle_only and sess.busy:
                    skipped_busy += 1
                    continue
                self._sessions.pop(cid, None)
                to_close.append(sess)
        for sess in to_close:
            try:
                sess.close(graceful=(not sess.busy))
            except Exception:
                pass
        return len(to_close), skipped_busy

    def safe_release_session(self, conversation_id: str, *, force: bool = False) -> tuple[bool, bool]:
        """按会话释放暖进程，返回 (released, skipped_busy)；force=False 时严格保护正在运行的会话。"""
        cid = str(conversation_id or "").strip()
        if not cid:
            return False, False
        with self._lock:
            sess = self._sessions.get(cid)
            if sess is None:
                return False, False
            if sess.busy and not force:
                return False, True
            self._sessions.pop(cid, None)
        sess.close(graceful=(not sess.busy))
        return True, False

    def shutdown_all(self) -> None:
        self._reaper_stop.set()
        self.release_all(idle_only=False)

    def owns_mcp_config(self, cwd: str | Path) -> bool:
        if not self.spec.exclusive_cwd:
            return False
        norm = CE._norm_dir(CE._canonical_cwd(cwd))
        if not norm:
            return False
        with self._lock:
            return any(
                s.norm_cwd == norm and bool(s.cleanup_hooks) and s.is_alive()
                for s in self._sessions.values()
            )

    def status_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            items = list(self._sessions.values())
        rows: list[dict[str, Any]] = []
        total_ram = 0.0
        for s in items:
            alive = s.is_alive()
            pid_v = s.proc.pid if getattr(s, "proc", None) is not None else 0
            ram = process_ram_mb(pid_v) if (alive and pid_v) else 0.0
            total_ram += ram
            rows.append(
                {
                    "engineId": self.engine_id,
                    "protocol": "stream-json",
                    "conversationId": s.conversation_id,
                    "pid": pid_v,
                    "alive": alive,
                    "busy": s.busy,
                    "turnsServed": s.turns_served,
                    "idleSec": round(max(0.0, now - s.last_active_at), 1),
                    "ramMb": ram,
                    "model": s.model,
                    "externalSessionId": s.external_session_id,
                    "cwd": s.cwd,
                }
            )
        busy_cnt = sum(1 for r in rows if r["busy"])
        return {
            "engineId": self.engine_id,
            "protocol": "stream-json",
            "count": len(rows),
            "busyCount": busy_cnt,
            "idleCount": len(rows) - busy_cnt,
            "maxSessions": self.max_sessions,
            "ttlSec": self.ttl_sec,
            "totalRamMb": round(total_ram, 1),
            "sessions": rows,
        }


# ---------------------------------------------------------------------------
# 宿主机全局暖池注册表（AGY + WorkBuddy + Codex App-Server 统一入口）
# ---------------------------------------------------------------------------

AGY_POOL = StreamJsonWarmPool(AGY_WARM_SPEC)
WORKBUDDY_POOL = StreamJsonWarmPool(WORKBUDDY_WARM_SPEC)
CLAUDE_POOL = StreamJsonWarmPool(CLAUDE_WARM_SPEC)

_REGISTRY_LOCK = threading.RLock()
_POOLS: dict[str, Any] = {p.engine_id: p for p in (AGY_POOL, WORKBUDDY_POOL, CLAUDE_POOL)}


def register_pool(engine_id: str, pool: Any) -> None:
    eid = str(engine_id or "").strip().lower()
    if not eid or pool is None:
        return
    with _REGISTRY_LOCK:
        _POOLS[eid] = pool


def get_pool(engine_id: str) -> Any:
    eid = str(engine_id or "").strip().lower()
    if not eid:
        return None
    with _REGISTRY_LOCK:
        existing = _POOLS.get(eid)
    if existing is not None:
        return existing
    adapter = _engine_adapter(eid)
    loader = getattr(getattr(adapter, "capabilities", None), "warm_pool_loader", "") if adapter is not None else ""
    if loader:
        mod_name, _, attr_name = loader.partition(":")
        if mod_name and attr_name:
            # 绝不在持锁期间执行 import，避免模块初始化回调 register_pool 时发生死锁
            try:
                mod = importlib.import_module(mod_name)
                pool = getattr(mod, attr_name, None)
                if pool is not None:
                    register_pool(eid, pool)
                    return pool
            except Exception:
                return None
    return None


def _iter_registered_pools() -> list[tuple[str, Any]]:
    # 懒加载所有声明了 warm_pool_loader 的适配器池（仅在已导入或首次查询时挂入，零进程启动开销）
    for eid, adapter in CE._ADAPTERS.items():
        if getattr(adapter.capabilities, "warm_pool_loader", ""):
            get_pool(eid)
    with _REGISTRY_LOCK:
        return list(_POOLS.items())


def all_pools_status() -> dict[str, Any]:
    engines: dict[str, Any] = {}
    all_sessions: list[dict[str, Any]] = []
    total_count = 0
    max_total = 0
    total_ram = 0.0
    for eid, pool in _iter_registered_pools():
        try:
            snap = pool.status_snapshot()
        except Exception:
            continue
        engines[eid] = snap
        total_count += int(snap.get("count") or 0)
        max_total += int(snap.get("maxSessions") or 0)
        total_ram += float(snap.get("totalRamMb") or 0.0)
        for row in snap.get("sessions") or []:
            if isinstance(row, dict):
                all_sessions.append(row)
    all_sessions.sort(key=lambda r: (not bool(r.get("busy")), float(r.get("idleSec") or 0.0)))
    busy_count = sum(1 for r in all_sessions if r.get("busy"))
    idle_count = max(0, len(all_sessions) - busy_count)
    return {
        "ok": True,
        "totalCount": total_count,
        "busyCount": busy_count,
        "idleCount": idle_count,
        "maxTotal": max_total,
        "totalRamMb": round(total_ram, 1),
        "engines": engines,
        "sessions": all_sessions,
    }


def safe_release_conversation(
    conversation_id: str,
    *,
    engine_id: str = "",
    force: bool = False,
) -> dict[str, int]:
    """安全释放单会话暖进程：force=False 时遇到运行中会话直接跳过保护。"""
    cid = str(conversation_id or "").strip()
    target = str(engine_id or "").strip().lower()
    released = 0
    skipped_busy = 0
    if not cid:
        return {"released": 0, "skippedBusy": 0}
    for eid, pool in _iter_registered_pools():
        if target and eid != target:
            continue
        try:
            if hasattr(pool, "safe_release_session"):
                ok_rel, was_busy = pool.safe_release_session(cid, force=force)
                if ok_rel:
                    released += 1
                if was_busy:
                    skipped_busy += 1
            elif force and pool.close_session(cid, graceful=True):
                released += 1
        except Exception:
            pass
    return {"released": released, "skippedBusy": skipped_busy}


def release_with_stats(*, engine_id: str = "", idle_only: bool = True) -> dict[str, int]:
    target = str(engine_id or "").strip().lower()
    released = 0
    skipped_busy = 0
    for eid, pool in _iter_registered_pools():
        if target and eid != target:
            continue
        try:
            if hasattr(pool, "release_with_stats"):
                r_cnt, b_cnt = pool.release_with_stats(idle_only=idle_only)
                released += int(r_cnt)
                skipped_busy += int(b_cnt)
            else:
                released += int(pool.release_all(idle_only=idle_only))
        except Exception:
            pass
    return {"released": released, "skippedBusy": skipped_busy}


def close_conversation_everywhere(
    conversation_id: str,
    *,
    graceful: bool = True,
    engine_id: str = "",
) -> dict[str, bool]:
    cid = str(conversation_id or "").strip()
    target = str(engine_id or "").strip().lower()
    out: dict[str, bool] = {}
    if not cid:
        return out
    for eid, pool in _iter_registered_pools():
        if target and eid != target:
            continue
        try:
            out[eid] = bool(pool.close_session(cid, graceful=graceful))
        except Exception:
            out[eid] = False
    return out


def abort_conversation_everywhere(conversation_id: str, *, engine_id: str = "") -> dict[str, bool]:
    cid = str(conversation_id or "").strip()
    target = str(engine_id or "").strip().lower()
    out: dict[str, bool] = {}
    if not cid:
        return out
    try:
        DISPATCH_MANAGER.mark_conversation_aborted(cid, engine_id=target)
    except Exception:
        pass
    for eid, pool in _iter_registered_pools():
        if target and eid != target:
            continue
        try:
            out[eid] = bool(pool.abort_session(cid))
        except Exception:
            out[eid] = False
    return out


# ---------------------------------------------------------------------------
# 执行层与传输层解耦：按派发标识 (dispatchId) 管理的暖池任务状态机与断线续接缓存
# ---------------------------------------------------------------------------

_DISPATCH_MAX_FRAMES = 20000
_DISPATCH_RETAIN_TTL_SEC = 600.0
_DISPATCH_MAX_RETAINED = 128
_PRE_CANCEL_TTL_SEC = 120.0


@dataclass
class WarmDispatchRecord:
    dispatch_id: str
    conversation_id: str
    engine_id: str
    run_id: str
    created_at: float
    updated_at: float
    state: str = "accepted"
    submitted: bool = False
    safe_fallback: bool = False
    fallback_reason: str = ""
    warm_hit: bool = False
    pid: int | None = None
    frames: list[str] = field(default_factory=list)
    base_seq: int = 0
    end_meta: dict[str, Any] = field(default_factory=dict)
    stop_requested: bool = False
    done: bool = False
    cond: threading.Condition = field(default_factory=threading.Condition)
    worker: threading.Thread | None = None
    stop_gate: threading.Lock = field(default_factory=threading.Lock)

    def snapshot(self, *, from_seq: int = 0, include_frames: bool = False) -> dict[str, Any]:
        with self.cond:
            next_seq = self.base_seq + len(self.frames)
            out: dict[str, Any] = {
                "ok": True,
                "found": True,
                "dispatchId": self.dispatch_id,
                "conversationId": self.conversation_id,
                "engineId": self.engine_id,
                "runId": self.run_id,
                "state": self.state,
                "submitted": self.submitted,
                "safeFallback": self.safe_fallback,
                "fallbackReason": self.fallback_reason,
                "warmHit": self.warm_hit,
                "pid": self.pid,
                "done": self.done,
                "stopRequested": self.stop_requested,
                "baseSeq": self.base_seq,
                "nextSeq": next_seq,
                "endMeta": dict(self.end_meta),
            }
            if include_frames:
                start = max(self.base_seq, int(from_seq or 0))
                out["frames"] = list(self.frames[start - self.base_seq :])
            return out


class WarmDispatchManager:
    """将暖池 CLI 执行生命周期与单次 HTTP 响应流解耦：
    1. 每次派发按 (conversationId, engineId, runId, dispatchId) 独立建账并由后台线程驱动 pool.run_turn_stream；
    2. HTTP 断连仅脱离观察者，不误杀正在执行的任务，客户端可凭 dispatchId + fromSeq 续接进度或复用可信终态；
    3. 携带旧 dispatchId/runId 的迟到 warm-stop 绝不误杀新一轮派发或已恢复空闲的健康暖进程。
    """

    def __init__(
        self,
        *,
        retain_ttl_sec: float = _DISPATCH_RETAIN_TTL_SEC,
        max_retained: int = _DISPATCH_MAX_RETAINED,
        max_frames: int = _DISPATCH_MAX_FRAMES,
    ) -> None:
        self._retain_ttl_sec = max(5.0, float(retain_ttl_sec))
        self._max_retained = max(8, int(max_retained))
        self._max_frames = max(64, int(max_frames))
        self._lock = threading.Lock()
        self._by_id: dict[str, WarmDispatchRecord] = {}
        self._running_by_key: dict[tuple[str, str], str] = {}
        self._slot_locks: dict[tuple[str, str], threading.Lock] = {}
        self._pre_cancelled: dict[str, float] = {}

    def _slot_lock(self, key: tuple[str, str]) -> threading.Lock:
        with self._lock:
            lk = self._slot_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._slot_locks[key] = lk
            return lk

    def _prune_locked(self, now: float) -> None:
        for did, ts in list(self._pre_cancelled.items()):
            if (now - ts) > _PRE_CANCEL_TTL_SEC:
                self._pre_cancelled.pop(did, None)
        completed: list[tuple[float, str]] = []
        for did, rec in list(self._by_id.items()):
            if rec.done:
                if (now - rec.updated_at) > self._retain_ttl_sec:
                    self._by_id.pop(did, None)
                else:
                    completed.append((rec.updated_at, did))
        overflow = len(self._by_id) - self._max_retained
        if overflow > 0 and completed:
            completed.sort(key=lambda item: item[0])
            for _, did in completed[:overflow]:
                self._by_id.pop(did, None)

    def _append_frame_locked(self, rec: WarmDispatchRecord, line: str) -> None:
        rec.frames.append(line)
        excess = len(rec.frames) - self._max_frames
        if excess > 0:
            del rec.frames[:excess]
            rec.base_seq += excess

    def _record_line(self, rec: WarmDispatchRecord, raw_line: str) -> None:
        line = str(raw_line or "").rstrip("\r\n")
        if not line:
            return
        ctrl: dict[str, Any] | None = None
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
                if isinstance(parsed, dict):
                    ctrl = parsed
            except ValueError:
                ctrl = None
        if ctrl is not None and ctrl.get("_modot_warm_ping"):
            return

        now = time.monotonic()
        with rec.cond:
            if ctrl is not None:
                if ctrl.get("_modot_warm_starting"):
                    if not rec.submitted and rec.state == "accepted":
                        rec.state = "starting"
                    if ctrl.get("pid"):
                        rec.pid = int(ctrl["pid"])
                    if "warmHit" in ctrl:
                        rec.warm_hit = bool(ctrl["warmHit"])
                    self._append_frame_locked(rec, line)
                elif ctrl.get("_modot_warm"):
                    if ctrl.get("fallback"):
                        if (not rec.submitted) and (ctrl.get("submitted") is not True):
                            rec.state = "rejected_before_submit"
                            rec.safe_fallback = True
                            rec.fallback_reason = str(ctrl["fallback"])
                            rec.done = True
                            norm_ctrl = dict(ctrl)
                            norm_ctrl["submitted"] = False
                            norm_ctrl["safeFallback"] = True
                            self._append_frame_locked(rec, json.dumps(norm_ctrl, ensure_ascii=False))
                        else:
                            err_meta = {
                                "_modot_warm_end": True,
                                "ok": False,
                                "error": f"post-submit fallback rejected: {ctrl.get('fallback')}",
                            }
                            rec.end_meta = err_meta
                            rec.state = "failed"
                            rec.done = True
                            self._append_frame_locked(rec, json.dumps(err_meta, ensure_ascii=False))
                    else:
                        rec.submitted = True
                        rec.state = "running"
                        rec.warm_hit = bool(ctrl.get("warmHit"))
                        if ctrl.get("pid"):
                            rec.pid = int(ctrl["pid"])
                        norm_ready = dict(ctrl)
                        norm_ready["submitted"] = True
                        self._append_frame_locked(rec, json.dumps(norm_ready, ensure_ascii=False))
                elif ctrl.get("_modot_warm_end"):
                    rec.end_meta = dict(ctrl)
                    if ctrl.get("aborted") or rec.stop_requested:
                        rec.state = "stopped"
                    elif ctrl.get("eof") or ctrl.get("unverified"):
                        rec.state = "unverified"
                    elif ctrl.get("ok") is True:
                        rec.state = "completed"
                    else:
                        rec.state = "failed"
                    rec.done = True
                    self._append_frame_locked(rec, line)
                else:
                    self._append_frame_locked(rec, line)
            else:
                self._append_frame_locked(rec, line)
            rec.updated_at = now
            rec.cond.notify_all()

    def _run_worker(self, rec: WarmDispatchRecord, pool: Any, turn_kwargs: dict[str, Any]) -> None:
        key = (rec.conversation_id, rec.engine_id)
        slot_lock = self._slot_lock(key)
        with slot_lock:
            with self._lock:
                if rec.stop_requested:
                    aborted_meta = {"_modot_warm_end": True, "aborted": True}
                    with rec.cond:
                        rec.state = "stopped"
                        rec.end_meta = aborted_meta
                        rec.done = True
                        rec.updated_at = time.monotonic()
                        self._append_frame_locked(rec, json.dumps(aborted_meta, ensure_ascii=False))
                        rec.cond.notify_all()
                    return
                self._running_by_key[key] = rec.dispatch_id
            try:
                call_kwargs = dict(turn_kwargs)
                if isinstance(pool, StreamJsonWarmPool):
                    def _on_submitted() -> None:
                        with rec.cond:
                            rec.submitted = True
                            if rec.state in {"accepted", "starting"}:
                                rec.state = "submitted"
                            rec.updated_at = time.monotonic()
                            rec.cond.notify_all()

                    call_kwargs["_on_submitted"] = _on_submitted

                for line in pool.run_turn_stream(**call_kwargs):
                    self._record_line(rec, line)
                    if rec.stop_requested and not rec.done:
                        try:
                            pool.abort_session(rec.conversation_id)
                        except Exception:
                            pass
            except Exception as exc:
                err_meta = {"_modot_warm_end": True, "ok": False, "error": str(exc)[:600], "unverified": True}
                self._record_line(rec, json.dumps(err_meta, ensure_ascii=False))
            finally:
                # 等待本派发已经开始的停止操作返回后，才把同会话槽位交给下一轮。
                with rec.stop_gate, self._lock:
                    if self._running_by_key.get(key) == rec.dispatch_id:
                        self._running_by_key.pop(key, None)
                with rec.cond:
                    if not rec.done:
                        if rec.stop_requested:
                            rec.state = "stopped"
                            if not rec.end_meta:
                                rec.end_meta = {"_modot_warm_end": True, "aborted": True}
                                self._append_frame_locked(rec, json.dumps(rec.end_meta, ensure_ascii=False))
                        else:
                            rec.state = "unverified"
                            if not rec.end_meta:
                                rec.end_meta = {
                                    "_modot_warm_end": True,
                                    "ok": False,
                                    "error": "warm stream terminated unexpectedly",
                                    "unverified": True,
                                }
                                self._append_frame_locked(rec, json.dumps(rec.end_meta, ensure_ascii=False))
                        rec.done = True
                        rec.updated_at = time.monotonic()
                        rec.cond.notify_all()

    def start_or_get_dispatch(
        self,
        *,
        pool: Any,
        dispatch_id: str,
        conversation_id: str,
        engine_id: str,
        run_id: str,
        turn_kwargs: dict[str, Any],
    ) -> tuple[WarmDispatchRecord, bool]:
        did = str(dispatch_id or "").strip() or f"wd_{uuid.uuid4().hex}"
        cid = str(conversation_id or "").strip()
        eid = str(engine_id or "").strip().lower()
        rid = str(run_id or "").strip()
        now = time.monotonic()

        with self._lock:
            self._prune_locked(now)
            existing = self._by_id.get(did)
            if existing is not None:
                if existing.conversation_id == cid and existing.engine_id == eid:
                    return existing, False
                raise ValueError("dispatchId conflict with another conversation/engine")

            if did in self._pre_cancelled:
                self._pre_cancelled.pop(did, None)
                aborted_meta = {"_modot_warm_end": True, "aborted": True}
                rec = WarmDispatchRecord(
                    dispatch_id=did,
                    conversation_id=cid,
                    engine_id=eid,
                    run_id=rid,
                    created_at=now,
                    updated_at=now,
                    state="stopped",
                    stop_requested=True,
                    done=True,
                    end_meta=aborted_meta,
                    frames=[json.dumps(aborted_meta, ensure_ascii=False)],
                )
                self._by_id[did] = rec
                return rec, False

            rec = WarmDispatchRecord(
                dispatch_id=did,
                conversation_id=cid,
                engine_id=eid,
                run_id=rid,
                created_at=now,
                updated_at=now,
            )
            self._by_id[did] = rec
            t = threading.Thread(
                target=self._run_worker,
                args=(rec, pool, dict(turn_kwargs)),
                name=f"warm-dispatch-{eid}-{did[:12]}",
                daemon=True,
            )
            rec.worker = t
            t.start()
            return rec, True

    def get_dispatch(
        self,
        dispatch_id: str,
        *,
        conversation_id: str = "",
        engine_id: str = "",
    ) -> WarmDispatchRecord | None:
        did = str(dispatch_id or "").strip()
        if not did:
            return None
        cid = str(conversation_id or "").strip()
        eid = str(engine_id or "").strip().lower()
        with self._lock:
            rec = self._by_id.get(did)
        if rec is None:
            return None
        if cid and rec.conversation_id != cid:
            return None
        if eid and rec.engine_id != eid:
            return None
        return rec

    def status_snapshot(
        self,
        dispatch_id: str,
        *,
        conversation_id: str = "",
        engine_id: str = "",
        from_seq: int = 0,
        include_frames: bool = False,
    ) -> dict[str, Any] | None:
        rec = self.get_dispatch(dispatch_id, conversation_id=conversation_id, engine_id=engine_id)
        if rec is None:
            return None
        return rec.snapshot(from_seq=from_seq, include_frames=include_frames)

    def stream_dispatch(
        self,
        rec: WarmDispatchRecord,
        *,
        from_seq: int = 0,
        include_attach_header: bool = False,
    ) -> Iterator[str]:
        if include_attach_header:
            with rec.cond:
                hdr = {
                    "_modot_warm_attach": True,
                    "dispatchId": rec.dispatch_id,
                    "conversationId": rec.conversation_id,
                    "engineId": rec.engine_id,
                    "runId": rec.run_id,
                    "state": rec.state,
                    "submitted": rec.submitted,
                    "safeFallback": rec.safe_fallback,
                    "warmHit": rec.warm_hit,
                    "pid": rec.pid,
                    "baseSeq": rec.base_seq,
                    "nextSeq": rec.base_seq + len(rec.frames),
                    "done": rec.done,
                }
            yield json.dumps(hdr, ensure_ascii=False)

        cursor = max(0, int(from_seq or 0))
        last_emit = time.monotonic()
        while True:
            batch: list[str] = []
            requested = cursor
            is_done = False
            with rec.cond:
                if cursor < rec.base_seq:
                    cursor = rec.base_seq
                idx = cursor - rec.base_seq
                if idx < len(rec.frames):
                    batch = list(rec.frames[idx:])
                    cursor += len(batch)
                    is_done = rec.done
                elif rec.done:
                    is_done = True
                else:
                    rec.cond.wait(timeout=0.25)
                    if cursor < rec.base_seq:
                        cursor = rec.base_seq
                    idx = cursor - rec.base_seq
                    if idx < len(rec.frames):
                        batch = list(rec.frames[idx:])
                        cursor += len(batch)
                    is_done = rec.done and (cursor >= rec.base_seq + len(rec.frames))

            # 发送期间缓存也会滚动。即便没有重连，也要通知慢读者实际的首帧序号。
            actual = cursor - len(batch)
            if actual > requested:
                yield json.dumps({"_modot_warm_gap": True, "baseSeq": actual})
            if batch:
                for ln in batch:
                    last_emit = time.monotonic()
                    yield ln
                if is_done:
                    return
                continue
            if is_done:
                return
            now = time.monotonic()
            if (now - last_emit) >= _HEARTBEAT_INTERVAL_SEC:
                last_emit = now
                yield '{"_modot_warm_ping":true}'

    def mark_conversation_aborted(self, conversation_id: str, *, engine_id: str = "") -> None:
        cid = str(conversation_id or "").strip()
        target = str(engine_id or "").strip().lower()
        if not cid:
            return
        with self._lock:
            recs = [
                r for r in self._by_id.values()
                if r.conversation_id == cid and (not target or r.engine_id == target) and not r.done
            ]
        for r in recs:
            with r.cond:
                r.stop_requested = True
                r.cond.notify_all()

    def abort_dispatch(
        self,
        conversation_id: str,
        *,
        engine_id: str = "",
        dispatch_id: str = "",
        run_id: str = "",
        pool_resolver: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        cid = str(conversation_id or "").strip()
        eid = str(engine_id or "").strip().lower()
        did = str(dispatch_id or "").strip()
        rid = str(run_id or "").strip()
        resolve_pool = pool_resolver or get_pool

        if not cid:
            return {"stopped": False, "stale": False, "engines": {}, "dispatchId": did}

        # 无派发标识与 runId 的会话级硬停（宿主停止按钮/撤回/子任务回收）：全量中止该会话
        if not did and not rid:
            stopped_map = abort_conversation_everywhere(cid, engine_id=eid)
            return {
                "stopped": any(stopped_map.values()),
                "stale": False,
                "engines": stopped_map,
                "dispatchId": "",
            }

        target_rec: WarmDispatchRecord | None = None
        should_abort_pool = False
        target_eid = eid
        now = time.monotonic()

        with self._lock:
            self._prune_locked(now)
            if did:
                rec = self._by_id.get(did)
                if rec is None:
                    # 若当前已有另一派发在运行，该回执必属迟到/过期，严禁触碰当前暖进程
                    active_other = any(
                        k[0] == cid and (not eid or k[1] == eid) and cur_did != did
                        for k, cur_did in self._running_by_key.items()
                    )
                    if active_other:
                        return {
                            "stopped": False,
                            "stale": True,
                            "reason": "different_dispatch_active",
                            "engines": {},
                            "dispatchId": did,
                        }
                    # 未见过的派发且当前无在途任务：记录预取消墓碑以防 stop 先于 turn 到达，但绝不误杀空闲暖进程
                    self._pre_cancelled[did] = now
                    return {
                        "stopped": False,
                        "stale": False,
                        "preCancelled": True,
                        "engines": {},
                        "dispatchId": did,
                    }
                if rec.conversation_id != cid or (eid and rec.engine_id != eid) or (rid and rec.run_id and rec.run_id != rid):
                    return {
                        "stopped": False,
                        "stale": True,
                        "reason": "identity_mismatch",
                        "engines": {},
                        "dispatchId": did,
                    }
                if rec.done:
                    return {
                        "stopped": False,
                        "stale": True,
                        "reason": "dispatch_already_terminal",
                        "state": rec.state,
                        "submitted": rec.submitted,
                        "safeFallback": rec.safe_fallback,
                        "engines": {},
                        "dispatchId": did,
                    }
                target_rec = rec
                target_eid = rec.engine_id
                rec.stop_requested = True
                should_abort_pool = (self._running_by_key.get((cid, rec.engine_id)) == rec.dispatch_id)
            else:
                # 仅带 runId：只允许中止与当前在途 runId 精确匹配的派发
                matched: list[WarmDispatchRecord] = []
                for (k_cid, k_eid), cur_did in self._running_by_key.items():
                    if k_cid != cid or (eid and k_eid != eid):
                        continue
                    cur_rec = self._by_id.get(cur_did)
                    if cur_rec is not None and (not cur_rec.done) and cur_rec.run_id == rid:
                        matched.append(cur_rec)
                if not matched:
                    return {
                        "stopped": False,
                        "stale": True,
                        "reason": "run_id_not_active",
                        "engines": {},
                        "dispatchId": "",
                    }
                target_rec = matched[0]
                target_eid = target_rec.engine_id
                target_rec.stop_requested = True
                should_abort_pool = True

        with target_rec.cond:
            target_rec.cond.notify_all()
            rec_state = target_rec.state
            rec_submitted = target_rec.submitted
            rec_safe_fb = target_rec.safe_fallback

        engines_map: dict[str, bool] = {}
        pool_aborted = False
        if should_abort_pool and target_eid:
            pool = resolve_pool(target_eid)
            # 解析池可能阻塞。真正执行前重新核对，且只锁住该派发，不占用管理锁等待进程退出。
            with target_rec.stop_gate:
                with self._lock:
                    if target_rec.done or self._running_by_key.get((cid, target_eid)) != target_rec.dispatch_id:
                        return {
                            "stopped": False, "stale": True, "reason": "dispatch_already_terminal",
                            "dispatchId": target_rec.dispatch_id, "engines": {},
                        }
                if pool is not None:
                    try:
                        pool_aborted = bool(pool.abort_session(cid))
                    except Exception:
                        pool_aborted = False
                    engines_map[target_eid] = pool_aborted

        return {
            "stopped": bool(pool_aborted or not should_abort_pool),
            "stale": False,
            "dispatchId": target_rec.dispatch_id,
            "state": rec_state,
            "submitted": rec_submitted,
            "safeFallback": rec_safe_fb,
            "engines": engines_map,
        }

    def shutdown_all(self) -> None:
        with self._lock:
            recs = list(self._by_id.values())
            self._running_by_key.clear()
        for rec in recs:
            with rec.cond:
                if not rec.done:
                    rec.stop_requested = True
                    rec.state = "stopped"
                    if not rec.end_meta:
                        rec.end_meta = {"_modot_warm_end": True, "aborted": True}
                        self._append_frame_locked(rec, json.dumps(rec.end_meta, ensure_ascii=False))
                    rec.done = True
                    rec.updated_at = time.monotonic()
                rec.cond.notify_all()


DISPATCH_MANAGER = WarmDispatchManager()


def abort_dispatch(
    conversation_id: str,
    *,
    engine_id: str = "",
    dispatch_id: str = "",
    run_id: str = "",
) -> dict[str, Any]:
    return DISPATCH_MANAGER.abort_dispatch(
        conversation_id,
        engine_id=engine_id,
        dispatch_id=dispatch_id,
        run_id=run_id,
    )


def release_all(*, engine_id: str = "", idle_only: bool = False) -> int:
    target = str(engine_id or "").strip().lower()
    released = 0
    for eid, pool in _iter_registered_pools():
        if target and eid != target:
            continue
        try:
            released += int(pool.release_all(idle_only=idle_only))
        except Exception:
            pass
    return released


def shutdown_all() -> None:
    try:
        DISPATCH_MANAGER.shutdown_all()
    except Exception:
        pass
    with _REGISTRY_LOCK:
        pools = list(_POOLS.values())
    for pool in pools:
        try:
            pool.shutdown_all()
        except Exception:
            pass


atexit.register(shutdown_all)
