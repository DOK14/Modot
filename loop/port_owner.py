"""Verify local listener ownership, including the launched process's descendants."""

# 主要引用方包括 `previews.py`。

import ctypes
import os
import socket
import struct
import subprocess
import sys
from pathlib import Path
from . import runtime as RT


_DARWIN_LOOPBACK_HOSTS = frozenset({
    "*",
    "0.0.0.0",
    "127.0.0.1",
    "::",
    "::1",
    "::ffff:0.0.0.0",
    "::ffff:127.0.0.1",
})


def _split_host_port(endpoint):
    text = endpoint.split(" ", 1)[0].strip()
    if text.startswith("["):
        end = text.find("]:")
        if end < 0:
            return None, None
        host, port_text = text[1:end], text[end + 2:]
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep:
            return None, None
    try:
        return host.lower(), int(port_text)
    except ValueError:
        return None, None


def _parse_darwin_lsof(text, port, client_port=None):
    """Extract owning PIDs from `lsof -nP -a -iTCP:<port> -F pn` output."""
    owners = set()
    current_pid = None
    for raw in text.splitlines():
        if not raw:
            continue
        tag, value = raw[0], raw[1:]
        if tag == "p":
            try:
                current_pid = int(value)
            except ValueError:
                current_pid = None
        elif tag == "n" and current_pid is not None:
            if client_port is not None:
                if "->" not in value:
                    continue
                local_raw, remote_raw = value.split("->", 1)
                local_host, local_port = _split_host_port(local_raw)
                _, remote_port = _split_host_port(remote_raw)
                if (
                    local_host in _DARWIN_LOOPBACK_HOSTS
                    and local_port == port
                    and remote_port == client_port
                ):
                    owners.add(current_pid)
            else:
                if "->" in value:
                    continue
                local_host, local_port = _split_host_port(value)
                if local_host in _DARWIN_LOOPBACK_HOSTS and local_port == port:
                    owners.add(current_pid)
    return owners


def _parse_ps_parents(text):
    parents = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            parents[int(parts[0])] = int(parts[1])
        except ValueError:
            continue
    return parents


def _darwin_listeners(port, client_port=None):
    state = "ESTABLISHED" if client_port is not None else "LISTEN"
    env = {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/bin"}
    try:
        lsof = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-a", f"-iTCP:{int(port)}", f"-sTCP:{state}", "-F", "pn"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
            env=env,
        )
        owners = _parse_darwin_lsof(lsof.stdout.decode("utf-8", "replace"), port, client_port)
        if not owners:
            return set(), {}
        ps = subprocess.run(
            ["/bin/ps", "-axo", "pid=,ppid="],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
            env=env,
        )
        if ps.returncode != 0:
            return set(), {}
        return owners, _parse_ps_parents(ps.stdout.decode("utf-8", "replace"))
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return set(), {}


_IPV6_LOOPBACK_ADDRS = frozenset({
    b"\x00" * 16,                                   # ::
    b"\x00" * 15 + b"\x01",                         # ::1
    b"\x00" * 10 + b"\xff\xff\x00\x00\x00\x00",     # ::ffff:0.0.0.0
    b"\x00" * 10 + b"\xff\xff\x7f\x00\x00\x01",     # ::ffff:127.0.0.1
})

_PROC_TCP6_LOOPBACK = frozenset({
    "00000000000000000000000000000000",
    "00000000000000000000000001000000",
    "0000000000000000FFFF000000000000",
    "0000000000000000FFFF00000100007F",
})


# `previews.py` 传入正在检查的进程与端口。
# 先核对进程创建身份，再查监听或具体连接的归属（同时覆盖 IPv4 与 IPv6/双栈回环），避免进程号重用时认错预览。
def owned_listener(port, pid, identity, client_port=None):
    if RT.identity(pid) != identity or identity in (None, "unknown"):
        return False
    if os.name == "nt":
        from ctypes import wintypes as T

        class Row4(ctypes.Structure):
            _fields_ = [
                (name, T.DWORD)
                for name in ("state", "local", "port", "remote", "remotePort", "pid")
            ]

        class Row6(ctypes.Structure):
            _fields_ = [
                ("local", ctypes.c_ubyte * 16),
                ("localScope", T.DWORD),
                ("port", T.DWORD),
                ("remote", ctypes.c_ubyte * 16),
                ("remoteScope", T.DWORD),
                ("remotePort", T.DWORD),
                ("state", T.DWORD),
                ("pid", T.DWORD),
            ]

        api = ctypes.WinDLL("iphlpapi")
        want_state = 5 if client_port else 2
        owners = set()

        size4 = T.DWORD(0)
        api.GetExtendedTcpTable(None, ctypes.byref(size4), False, 2, 5, 0)
        if size4.value:
            buf4 = ctypes.create_string_buffer(size4.value)
            if not api.GetExtendedTcpTable(buf4, ctypes.byref(size4), False, 2, 5, 0):
                count4 = T.DWORD.from_buffer(buf4).value
                rows4 = (Row4 * count4).from_buffer(buf4, ctypes.sizeof(T.DWORD))
                for row in rows4:
                    if (
                        row.state == want_state
                        and socket.ntohs(row.port & 0xFFFF) == port
                        and (
                            client_port is None
                            or socket.ntohs(row.remotePort & 0xFFFF) == client_port
                        )
                        and socket.inet_ntoa(struct.pack("<I", row.local))
                        in {"0.0.0.0", "127.0.0.1"}
                    ):
                        owners.add(int(row.pid))

        size6 = T.DWORD(0)
        api.GetExtendedTcpTable(None, ctypes.byref(size6), False, 23, 5, 0)
        if size6.value:
            buf6 = ctypes.create_string_buffer(size6.value)
            if not api.GetExtendedTcpTable(buf6, ctypes.byref(size6), False, 23, 5, 0):
                count6 = T.DWORD.from_buffer(buf6).value
                rows6 = (Row6 * count6).from_buffer(buf6, ctypes.sizeof(T.DWORD))
                for row in rows6:
                    if (
                        row.state == want_state
                        and socket.ntohs(row.port & 0xFFFF) == port
                        and (
                            client_port is None
                            or socket.ntohs(row.remotePort & 0xFFFF) == client_port
                        )
                        and bytes(row.local) in _IPV6_LOOPBACK_ADDRS
                    ):
                        owners.add(int(row.pid))

        if not owners:
            return False

        class Entry(ctypes.Structure):
            _fields_ = [
                ("size", T.DWORD),
                ("usage", T.DWORD),
                ("pid", T.DWORD),
                ("heap", ctypes.c_size_t),
                ("module", T.DWORD),
                ("threads", T.DWORD),
                ("parent", T.DWORD),
                ("priority", T.LONG),
                ("flags", T.DWORD),
                ("exe", T.WCHAR * 260),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateToolhelp32Snapshot.restype = T.HANDLE
        kernel.CloseHandle.argtypes = [T.HANDLE]
        kernel.Process32FirstW.argtypes = [T.HANDLE, ctypes.POINTER(Entry)]
        kernel.Process32NextW.argtypes = [T.HANDLE, ctypes.POINTER(Entry)]
        handle = kernel.CreateToolhelp32Snapshot(2, 0)
        if handle == ctypes.c_void_p(-1).value:
            return False
        parents = {}
        try:
            entry = Entry()
            entry.size = ctypes.sizeof(Entry)
            more = kernel.Process32FirstW(handle, ctypes.byref(entry))
            while more:
                parents[int(entry.pid)] = int(entry.parent)
                more = kernel.Process32NextW(handle, ctypes.byref(entry))
        finally:
            kernel.CloseHandle(handle)
    elif sys.platform == "darwin":
        owners, parents = _darwin_listeners(port, client_port)
        if not owners:
            return False
    else:
        owners, parents = set(), {}
        inodes = set()
        try:
            for proc_file, allowed_addrs in (
                (Path("/proc/net/tcp"), {"00000000", "0100007F"}),
                (Path("/proc/net/tcp6"), _PROC_TCP6_LOOPBACK),
            ):
                if not proc_file.exists():
                    continue
                for line in proc_file.read_text().splitlines()[1:]:
                    row = line.split()
                    if (
                        int(row[1].split(":")[1], 16) == port
                        and row[3] == ("01" if client_port else "0A")
                        and (
                            client_port is None
                            or int(row[2].split(":")[1], 16) == client_port
                        )
                        and row[1].split(":")[0].upper() in allowed_addrs
                    ):
                        inodes.add(row[9])
            for directory in Path("/proc").iterdir():
                if not directory.name.isdigit():
                    continue
                try:
                    parents[int(directory.name)] = int(
                        (directory / "stat").read_text().rsplit(")", 1)[1].split()[1]
                    )
                    if any(
                        os.readlink(fd)
                        in {"socket:[" + inode + "]" for inode in inodes}
                        for fd in (directory / "fd").iterdir()
                    ):
                        owners.add(int(directory.name))
                except OSError:
                    continue
        except OSError:
            return False
    return ancestry_owned(owners, parents, pid, identity)


def ancestry_owned(owners, parents, pid, identity):
    if identity in (None, "unknown"):
        return False
    for owner in owners:
        seen = set()
        current = owner
        child_birth = None
        while current not in seen and current:
            birth = RT.identity(current)
            if (
                birth in (None, "unknown")
                or int(birth) < int(identity)
                or (child_birth is not None and int(birth) > child_birth)
            ):
                break
            if current == pid:
                return birth == identity
            seen.add(current)
            child_birth = int(birth)
            current = parents.get(current, 0)
    return False
