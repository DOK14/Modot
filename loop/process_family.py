"""Owned Windows process family lifetime, independent of adapter PID lifetime."""

# 主要引用方包括 `workbench.py` 和 `safe_executor.py`。

import ctypes
import os
import signal
import subprocess
import time


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("times", ctypes.c_longlong * 4),
        ("faults", ctypes.c_uint32),
        ("total", ctypes.c_uint32),
        ("active", ctypes.c_uint32),
        ("terminated", ctypes.c_uint32),
    ]


class _ProcessBasicInformation(ctypes.Structure):
    _fields_ = [
        ("exit_status", ctypes.c_size_t),
        ("peb_base_address", ctypes.c_void_p),
        ("affinity_mask", ctypes.c_size_t),
        ("base_priority", ctypes.c_size_t),
        ("unique_process_id", ctypes.c_size_t),
        ("inherited_from_unique_process_id", ctypes.c_size_t),
    ]


def _parent_pid(handle):
    if os.name != "nt":
        return None
    from ctypes import wintypes

    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    query = ntdll.NtQueryInformationProcess
    query.argtypes = [
        wintypes.HANDLE,
        ctypes.c_uint,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    query.restype = ctypes.c_long
    info = _ProcessBasicInformation()
    if query(handle, 0, ctypes.byref(info), ctypes.sizeof(info), None) != 0:
        return None
    return int(info.inherited_from_unique_process_id)


def _process_alive(kernel, handle):
    from ctypes import wintypes

    get_times = kernel.GetProcessTimes
    get_times.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    get_times.restype = wintypes.BOOL
    vals = [ctypes.c_ulonglong() for _ in range(4)]
    if not get_times(handle, *(ctypes.byref(v) for v in vals)):
        return False
    return vals[1].value == 0


def _active(kernel, handle):
    from ctypes import wintypes
    query = kernel.QueryInformationJobObject
    query.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                      wintypes.DWORD, ctypes.c_void_p]
    query.restype = wintypes.BOOL
    info = _Accounting()
    if not query(handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
        raise OSError("进程族状态未确认")
    return info.active


def job_process_count(name):
    """查询 Windows 作业中的活动进程数。作业已退出时返回 0，无法打开时返回 None。"""
    if os.name != "nt":
        return 0
    from ctypes import wintypes
    from . import isolate

    kernel = isolate._lib()["k32"]
    open_job = kernel.OpenJobObjectW
    open_job.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    open_job.restype = wintypes.HANDLE
    handle = open_job(4, False, name)  # JOB_OBJECT_QUERY
    if not handle:
        return 0 if ctypes.get_last_error() == 2 else None  # ERROR_FILE_NOT_FOUND
    try:
        return _active(kernel, handle)
    finally:
        kernel.CloseHandle(handle)


def job_quiet(name):
    return job_process_count(name) == 0


def _posix_session_members(sid):
    try:
        rows = subprocess.check_output(
            ["/bin/ps", "-axo", "pid=,stat="],
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    members = []
    for row in rows.splitlines():
        parts = row.split()
        if len(parts) < 2:
            continue
        if parts[1].startswith(b"Z"):
            continue
        try:
            pid = int(parts[0])
            if os.getsid(pid) == sid:
                members.append(pid)
        except (ValueError, ProcessLookupError, PermissionError, OSError):
            continue
    return members


class Family:
    def __init__(self, process=None, memory=None, processes=None, *, name=None):
        self.handle = None
        self._posix_pid = None
        if os.name != "nt":
            if os.name == "posix" and process is not None:
                pid = int(process.pid)
                try:
                    if os.getsid(pid) == pid or os.getpgid(pid) == pid:
                        self._posix_pid = pid
                except (ProcessLookupError, PermissionError, OSError):
                    self._posix_pid = pid
            return
        from . import isolate
        from ctypes import wintypes

        lib = isolate._lib()
        self.kernel = lib["k32"]
        ctypes.set_last_error(0)
        self.handle = self.kernel.CreateJobObjectW(None, name)
        already_exists = name and ctypes.get_last_error() == 183
        limits = lib["EXT"]()
        limits.BasicLimitInformation.LimitFlags = (
            isolate.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        )
        if memory is not None:
            limits.BasicLimitInformation.LimitFlags |= 0x00000200  # JOB_MEMORY
            limits.JobMemoryLimit = memory
        if processes is not None:
            limits.BasicLimitInformation.LimitFlags |= 0x00000008  # ACTIVE_PROCESS
            limits.BasicLimitInformation.ActiveProcessLimit = processes
        try:
            if (
                not self.handle or already_exists
                or not self.kernel.SetInformationJobObject(
                    self.handle,
                    isolate.JobObjectExtendedLimitInformation,
                    ctypes.byref(limits),
                    ctypes.sizeof(limits),
                )
                or (process is not None and not self.kernel.AssignProcessToJobObject(
                    self.handle, int(process._handle)
                ))
            ):
                raise OSError("无法建立调试进程树所有权")
            self.kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
            self.kernel.TerminateJobObject.restype = wintypes.BOOL
            self.kernel.QueryInformationJobObject.argtypes = [
                wintypes.HANDLE,
                ctypes.c_int,
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.c_void_p,
            ]
            self.kernel.QueryInformationJobObject.restype = wintypes.BOOL
        except Exception:
            if self.handle:
                self.kernel.CloseHandle(self.handle)
                self.handle = None
            raise

    def memory_limit(self):
        """Read the applied Job limit, rather than echoing a requested value."""
        if not self.handle:
            raise OSError('隔离进程族已关闭，无法核对内存额度')
        from . import isolate
        info = isolate._lib()['EXT']()
        if not self.kernel.QueryInformationJobObject(
            self.handle, isolate.JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info), None
        ):
            raise OSError('无法读取隔离进程的实际内存额度')
        return int(info.JobMemoryLimit) if info.BasicLimitInformation.LimitFlags & 0x200 else None

    def assign_pid(self, pid, expected_parent=None):
        """Attach an already-running child process into this Windows Job Object."""
        if not self.handle or os.name != "nt":
            return False
        try:
            target = int(pid)
        except (TypeError, ValueError):
            return False
        if target <= 0:
            return False
        # PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION
        handle = self.kernel.OpenProcess(0x0001 | 0x0100 | 0x1000, False, target)
        if not handle:
            return False
        try:
            if not _process_alive(self.kernel, handle):
                return False
            if expected_parent is not None and _parent_pid(handle) != int(expected_parent):
                return False
            return bool(self.kernel.AssignProcessToJobObject(self.handle, handle))
        finally:
            self.kernel.CloseHandle(handle)

    def close(self):
        if os.name != "nt":
            pid = self._posix_pid
            if not pid:
                return
            self._posix_pid = None
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            for member in _posix_session_members(pid):
                try:
                    os.kill(member, signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                descendants = [m for m in _posix_session_members(pid) if m != pid]
                if not descendants:
                    return
                for member in descendants:
                    try:
                        os.kill(member, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                time.sleep(0.02)
            return
        if not self.handle:
            return

        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise OSError("调试进程树终止未确认")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if _active(self.kernel, self.handle) == 0:
                self.kernel.CloseHandle(self.handle)
                self.handle = None
                return
            time.sleep(0.02)
        raise OSError("调试子进程退出尚未确认")
