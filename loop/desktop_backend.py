#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""可插拔桌面与内置浏览器执行后端——统一封装不抢键鼠的独立通道与主桌面受控子进程。

架构边界：
    - `DesktopBackend` 定义统一能力接口，`isolated_input=True` 代表通道自带独立键鼠，
      Modot 可直接执行（无需向用户额外申请“接管主桌面真实鼠标键盘”）。
    - `BuiltinBrowserCdpBackend` (`isolated_input=True`)：直连 Electron `bridge-v2.cjs` 的本机鉴权端口，
      对 Modot 内置标签页执行 AXTree / DOM / Canvas 坐标鼠标键盘（CDP Input 域）与单页截图，0 抢焦点。
    - `HostDesktopBackend` (`isolated_input=False`)：拉起并监管独立子进程 `loop/desktop_helper.py`；
      遇卡死目标窗口时停止信号可在几十毫秒内强杀子进程；遇到管理员目标窗口且用户显式同意时，
      支持通过 Windows 官方 UAC (`ShellExecuteW("runas")`) 拉起短生命周期提权助手，结束即销毁。
    - `register_backend()` 保留给未来外部或社区扩展（例如本地 VM / WSL2 虚拟屏 / Pro 子会话），
      接入后上层 5 工具协议、权限 1A、视觉留证与滚动剪枝全部零改动复用。
"""
from __future__ import annotations

import atexit
from contextlib import suppress
import ctypes
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

from . import desktop_coop as COOP
from . import desktop_cursor as CURSOR
from . import paths as PATHS
from . import workbench as W
from .core_runtime import tool_python


class DesktopBackend:
    """桌面 / 浏览器执行后端统一基类。"""

    name: str = "base"
    isolated_input: bool = False  # True = 自带独立虚拟键鼠，不抢用户主桌面

    def available(self) -> bool:
        return True

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict]:
        return []

    def owns_target(self, target_id: str) -> bool:
        return False

    def focus(self, target_id: str, payload: dict) -> dict:
        return dict(ok=True, skipped=True)

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        should_stop=None,
    ) -> dict:
        """统一窗口管理原语（move/resize/maximize/minimize/restore/close），子类按平台实现。"""
        return dict(
            ok=False,
            errorCode="unsupported_window_management",
            action=str(action or ""),
            targetId=target_id,
            executionBackend=self.name,
            isolatedInput=bool(self.isolated_input),
            inputOccupied=False,
            error=f"执行后端 {self.name} 不支持窗口管理操作：{action}",
        )

    def restore_window(self, target_id: str, *, should_stop=None) -> dict:
        """还原处于最小化状态的目标窗口（默认委托 manage_window('restore')）。"""
        return self.manage_window(target_id, "restore", should_stop=should_stop)

    def observe(self, target_id: str, **kwargs) -> dict:
        raise NotImplementedError

    def act(self, target_id: str, **kwargs) -> dict:
        raise NotImplementedError

    def close(self) -> None:
        return None


class IsolatedDesktopBackend(DesktopBackend):
    """自带独立虚拟键鼠/桌面的隔离后端基类（如内置浏览器 CDP、本地 VM、WSL2 虚拟屏等）。"""

    isolated_input: bool = True


# ─────────────────────────── 1. 内置浏览器 CDP 后端 ───────────────────────────

class BuiltinBrowserCdpBackend(IsolatedDesktopBackend):
    """通过本机随机 Token 鉴权回环接口直连 Modot Electron `browser-view.cjs` 的 CDP 通道。"""

    name = "builtin_browser_cdp"
    isolated_input = True

    def _bridge_meta(self) -> dict | None:
        path = W.P.data_root() / "runs" / "workbench" / "browser-cdp-bridge.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("port") and data.get("token"):
                return data
        except (OSError, ValueError):
            return None
        return None

    def available(self) -> bool:
        return self._bridge_meta() is not None

    def owns_target(self, target_id: str) -> bool:
        return isinstance(target_id, str) and target_id.startswith("tab:")

    def _call(self, route: str, body: dict, timeout: float = 12.0) -> dict:
        meta = self._bridge_meta()
        if not meta:
            return dict(ok=False, errorCode="browser_bridge_unavailable", error="Modot 内置浏览器未运行或桥接未就绪。")
        url = f"http://127.0.0.1:{int(meta['port'])}{route}"
        if route in ("/cdp/act", "/cdp/focus"):
            # 用户关闭监看后，同一轮切换网页也不再弹窗。运行编号来自主循环，不由模型填写。
            from .tools import current_call
            body = dict(body, monitorRun=(current_call() or {}).get("runId"))
        req = urllib.request.Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Browser-Token": str(meta["token"]),
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                detail = json.loads(err.read().decode("utf-8"))
            except Exception:
                detail = {"error": str(err)}
            return dict(ok=False, errorCode="browser_cdp_error", error=detail.get("error") or str(err))
        except Exception as exc:
            if route == "/cdp/observe" and isinstance(getattr(exc, "reason", exc), TimeoutError):
                return dict(ok=False, errorCode="browser_observe_timeout",
                            error=f"内置浏览器在 {timeout:g} 秒内没有返回页面观察结果。可重新观察当前标签页，无需重复点击。")
            return dict(ok=False, errorCode="browser_bridge_unreachable", error=f"连接内置浏览器失败：{exc}")

    def list_targets_with_status(self, query: str = "", include_minimized: bool = True) -> tuple[list[dict], dict]:
        """枚举内置浏览器标签，并显式区分「0 个已开标签」与「桥接未就绪/查询失败」。"""
        res = self._call("/cdp/list", {"query": query or ""}, timeout=4.0)
        if not res.get("ok"):
            return [], dict(
                status="bridge_unavailable" if res.get("errorCode") in {"browser_bridge_unavailable", "browser_bridge_unreachable"} else "error",
                errorCode=res.get("errorCode") or "browser_list_failed",
                error=res.get("error") or "无法查询 Modot 内置浏览器标签列表",
            )
        targets = []
        for tab in res.get("tabs") or []:
            targets.append(dict(
                targetId=f"tab:{tab['id']}",
                kind="builtin_tab",
                backend=self.name,
                canObserve=True,
                canDomControl=True,
                canUiaControl=False,
                isolatedInput=True,
                isExternalBrowser=False,
                title=tab.get("title") or tab.get("url") or "",
                url=tab.get("url") or "",
                appName="Modot 内置浏览器",
                state="blocked" if tab.get("blocked") else ("visible" if tab.get("active") else "visible_background"),
                elevated=False,
                loadFailed=bool(tab.get("loadFailed")),
                previewId=tab.get("previewId"),
                isGithub=bool(tab.get("isGithub")),
            ))
        return targets, dict(
            status=(
                "ready" if targets
                else ("filtered_empty" if (bool(str(query or "").strip()) and int(res.get("totalTabCount") or 0) > 0) else "empty")
            ),
            tabCount=len(targets),
            totalTabCount=int(res.get("totalTabCount") if res.get("totalTabCount") is not None else len(targets)),
            supportedActions=[
                "click", "click_at", "double_click", "right_click", "move", "drag",
                "scroll", "scroll_at", "scroll_until", "invoke", "toggle", "set_value",
                "select", "type_text", "paste_text", "press_key", "keypress", "hotkey",
                "navigate", "wait_ms", "verify_input_text", "assert_changed", "sequence", "batch", "annotate",
            ],
        )

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict]:
        targets, _ = self.list_targets_with_status(query=query, include_minimized=include_minimized)
        return targets

    def open_page(self, url: str, *, conversation_id: str | None = None, should_stop=None) -> dict:
        """从 0 标签起步：在 Modot 内置浏览器新建独立隔离标签并等待首跳加载完成。"""
        if should_stop and should_stop():
            return dict(ok=False, errorCode="cancelled", status="stopped", inputOccupied=False,
                        error="操作已停止，未打开内置浏览器页面。")
        res = self._call("/cdp/open", {"url": str(url or "").strip(), "conversationId": conversation_id or ""}, timeout=25.0)
        res.setdefault("executionBackend", self.name)
        res.setdefault("isolatedInput", True)
        res.setdefault("inputOccupied", False)
        res.setdefault("inputIsolation", "isolated_session")
        return res

    def focus(self, target_id: str, payload: dict) -> dict:
        """更新或清除内置浏览器页内 Modot 独立模拟焦点标记（不抢焦点、不吃点击；支持 reveal 切回原标签）。"""
        is_clear = bool(payload.get("clear")) or not target_id
        if is_clear and (not payload.get("reveal")) and not getattr(self, "_focus_active", False):
            return dict(ok=True, cleared=True)
        tab_id = target_id.split("tab:", 1)[1] if target_id.startswith("tab:") else target_id
        self._focus_active = not is_clear
        return self._call("/cdp/focus", {"id": tab_id, **payload}, timeout=3.0)

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        should_stop=None,
    ) -> dict:
        """内置浏览器标签页属于应用内视图，不支持宿主机窗口级管理操作。"""
        return dict(
            ok=False,
            errorCode="unsupported_for_builtin_browser",
            action=str(action or ""),
            targetId=target_id,
            executionBackend=self.name,
            isolatedInput=True,
            inputOccupied=False,
            error="Modot 内置浏览器标签页不支持宿主机窗口管理操作（move/resize/maximize/minimize/restore/close）。",
        )

    def restore_window(self, target_id: str, *, should_stop=None) -> dict:
        return self.manage_window(target_id, "restore", should_stop=should_stop)

    def observe(self, target_id: str, **kwargs) -> dict:
        tab_id = target_id.split("tab:", 1)[1]
        res = self._call("/cdp/observe", {
            "id": tab_id,
            "capture": kwargs.get("capture", "none"),
            "crop_bounds": kwargs.get("crop_bounds"),
            "element_id": kwargs.get("element_id"),
            "max_nodes": int(kwargs.get("max_nodes") or 160),
            "text_offset": int(kwargs.get("text_offset") or 0),
            "max_text_chars": int(kwargs.get("max_text_chars") or 6000),
            "zoom_scale": float(kwargs.get("zoom_scale") or 1.0),
        })
        if res.get("ok"):
            self._focus_active = True
            res.setdefault("targetId", target_id)
            res["executionBackend"] = self.name
            res["inputIsolation"] = "isolated_session"
        return res

    def act(self, target_id: str, *, should_stop=None, **kwargs) -> dict:
        # 停止回调只在宿主执行，浏览器桥只接收动作数据。
        if should_stop and should_stop():
            return dict(ok=False, errorCode="cancelled", status="stopped", inputOccupied=False,
                        error="操作已停止，未向内置浏览器发送动作。")
        tab_id = target_id.split("tab:", 1)[1]
        # 操作开始时就能看到监看窗，即使之后页面超时，收尾也要通知宿主关闭。
        self._focus_active = True
        res = self._call("/cdp/act", {"id": tab_id, **kwargs})
        if res.get("ok"):
            res.setdefault("targetId", target_id)
            res["executionBackend"] = self.name
            res["inputOccupied"] = False
            res["inputIsolation"] = "isolated_session"
        return res


# ─────────────────────────── 2. 主桌面受控子进程后端 ───────────────────────────

class _StdioHelperProcess:
    """管理单个普通权限 `desktop_helper.py --stdio` 子进程，支持停止钩子毫秒级强杀。"""

    def __init__(self, python_exe: str | None = None) -> None:
        self._python = python_exe or tool_python() or sys.executable
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._seq = 0

    def _ensure_started(self) -> subprocess.Popen:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        src_root = Path(__file__).resolve().parent.parent
        env = dict(
            os.environ,
            PYTHONPATH=str(src_root) + (os.pathsep + os.environ["PYTHONPATH"] if os.environ.get("PYTHONPATH") else ""),
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
        )
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._proc = subprocess.Popen(
            [self._python, "-m", "loop.desktop_helper", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(src_root),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=flags,
        )
        return self._proc

    def busy(self) -> bool:
        return bool(self._lock.locked())

    def kill(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            # 子进程被强杀或意外退出时，由宿主进程兜底瞬时还原系统指针，杜绝残留
            CURSOR.restore_system_cursors()

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        with self._lock:
            proc = self._ensure_started()
            self._seq += 1
            req_id = self._seq
            line = json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=True) + "\n"
            result_box: list[dict | None] = [None]
            err_box: list[Exception | None] = [None]

            def _io():
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    raw = proc.stdout.readline()
                    if not raw:
                        err_box[0] = RuntimeError("桌面执行助手进程意外退出")
                        return
                    parsed = json.loads(raw)
                    result_box[0] = parsed.get("result") if isinstance(parsed, dict) else {"ok": False, "error": "回执格式无效"}
                except Exception as exc:
                    err_box[0] = exc

            worker = threading.Thread(target=_io, daemon=True)
            worker.start()
            deadline = time.monotonic() + timeout
            while worker.is_alive():
                if should_stop and should_stop():
                    self.kill()
                    worker.join(timeout=0.3)
                    return dict(ok=False, errorCode="cancelled", status="stopped", inputOccupied=False,
                                error="收到停止信号，已立即终止桌面执行助手，不再执行后续动作。")
                if time.monotonic() > deadline:
                    self.kill()
                    worker.join(timeout=0.3)
                    return dict(ok=False, errorCode="helper_timeout", status="app_busy", inputOccupied=False,
                                error="目标窗口长时间无响应，已安全中止本次桌面探测；Modot 仍保持响应。")
                worker.join(timeout=0.05)

            if err_box[0] is not None:
                self.kill()
                return dict(ok=False, errorCode="helper_crashed", inputOccupied=False, error=str(err_box[0]))
            return result_box[0] or dict(ok=False, errorCode="helper_empty", error="桌面助手未返回回执")


class _ElevatedHelperSession:
    """按需通过 Windows 原生 UAC (`ShellExecuteW("runas")`) 拉起的短生命周期高权限助手。"""

    def __init__(self, python_exe: str | None = None) -> None:
        self._python = python_exe or tool_python() or sys.executable
        self._port: int | None = None
        self._token: str = ""
        self._port_file: Path | None = None
        self._bound_session_id: str = ""
        self._bound_run_id: str = ""
        self._active_conns: set[http.client.HTTPConnection] = set()
        self._state_lock = threading.Lock()
        self._lock = threading.Lock()

    def active(self) -> bool:
        with self._state_lock:
            return self._port is not None and bool(self._token)

    def bind_turn(self, *, session_id: str = "", run_id: str = "") -> None:
        with self._state_lock:
            self._bound_session_id = str(session_id or "")
            self._bound_run_id = str(run_id or "")

    def matches_current_turn(self) -> bool:
        with self._state_lock:
            bound_sid = self._bound_session_id
            bound_run = self._bound_run_id
        if not bound_sid and not bound_run:
            return True
        try:
            from .tools import current_call
            cur = current_call() or {}
        except Exception:
            return True
        cur_sid = str(cur.get("sessionId") or "")
        cur_run = str(cur.get("runId") or "")
        if bound_sid and cur_sid and cur_sid != bound_sid:
            return False
        if bound_run and cur_run and cur_run != bound_run:
            return False
        return True

    @staticmethod
    def _abort_conn(conn: http.client.HTTPConnection | None) -> None:
        if conn is None:
            return
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _send_shutdown(port: int, token: str, *, timeout: float = 0.35) -> None:
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=max(0.05, float(timeout)))
            conn.request(
                "POST",
                "/rpc",
                body=b'{"method":"shutdown"}',
                headers={
                    "Content-Type": "application/json",
                    "X-Modot-Helper-Token": token,
                },
            )
            resp = conn.getresponse()
            resp.read()
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def start_via_uac(self, timeout: float = 20.0, should_stop=None, *, session_id: str = "", run_id: str = "") -> dict:
        if sys.platform != "win32":
            return dict(ok=False, errorCode="unsupported_os", error="仅 Windows 支持 UAC 提权")
        with self._lock:
            if should_stop and should_stop():
                return dict(ok=False, errorCode="cancelled", error="已取消 UAC 提权等待")
            if self.active():
                ping = self.call("ping", {}, timeout=3.0, should_stop=should_stop)
                if ping.get("ok"):
                    self.bind_turn(session_id=session_id, run_id=run_id)
                    return dict(ok=True, elevated=bool(ping.get("selfElevated")))
                self.close()
                if ping.get("errorCode") == "cancelled":
                    return ping
            token = uuid.uuid4().hex + uuid.uuid4().hex
            port_file = Path(tempfile.gettempdir()) / f"modot-elevated-helper-{uuid.uuid4().hex[:12]}.json"
            helper_script, owner = Path(__file__).resolve().with_name("desktop_helper.py"), port_file.with_suffix(".owner")
            args = f'"{helper_script}" --loopback-server --port-file "{port_file}" --token "{token}" --owner-file "{owner}"'
            owner.write_text(str(os.getpid()), encoding="ascii")
            try:
                rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", self._python, args, str(helper_script.parent.parent), 0)
                if rc <= 32:
                    return dict(ok=False, errorCode="uac_declined", error="用户取消了 Windows UAC 提权或系统拒绝拉起高权限助手。")
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if should_stop and should_stop():
                        return dict(ok=False, errorCode="cancelled", error="已取消 UAC 提权等待")
                    if port_file.is_file():
                        meta = json.loads(port_file.read_text(encoding="utf-8"))
                        with self._state_lock:
                            self._port, self._token, self._port_file = int(meta["port"]), token, port_file
                            self._bound_session_id, self._bound_run_id = str(session_id or ""), str(run_id or "")
                        return dict(ok=True, pid=meta.get("pid"), elevated=bool(meta.get("elevated")))
                    time.sleep(0.1)
                return dict(ok=False, errorCode="uac_timeout", error="高权限助手未在规定时间内就绪")
            finally:
                if self._port_file != port_file:
                    owner.unlink(missing_ok=True)

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        if should_stop and should_stop():
            self.close(shutdown_timeout=0.25)
            return dict(
                ok=False,
                errorCode="cancelled",
                status="stopped",
                inputOccupied=False,
                error="收到停止信号，已立即终止高权限桌面助手请求。",
            )
        with self._state_lock:
            port = self._port
            token = self._token
        if port is None or not token:
            return dict(ok=False, errorCode="elevated_not_started", error="高权限助手尚未启动")

        payload = json.dumps({"method": method, "params": params or {}}, ensure_ascii=False).encode("utf-8")
        result_box: list[dict | None] = [None]
        err_box: list[Exception | None] = [None]
        conn_box: list[http.client.HTTPConnection | None] = [None]
        cancel_ev = threading.Event()
        req_timeout = max(0.2, float(timeout))

        def _io() -> None:
            conn = http.client.HTTPConnection("127.0.0.1", int(port), timeout=req_timeout)
            with self._state_lock:
                if cancel_ev.is_set() or self._port != port:
                    return
                conn_box[0] = conn
                self._active_conns.add(conn)
            try:
                conn.connect()
                with self._state_lock:
                    if cancel_ev.is_set() or self._port != port:
                        self._abort_conn(conn)
                        return
                conn.request(
                    "POST",
                    "/rpc",
                    body=payload,
                    headers={
                        "Content-Type": "application/json; charset=utf-8",
                        "X-Modot-Helper-Token": token,
                    },
                )
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status != 200:
                    err_box[0] = RuntimeError(f"HTTP {resp.status}")
                    return
                parsed = json.loads(raw.decode("utf-8"))
                result_box[0] = parsed if isinstance(parsed, dict) else {"ok": False, "error": "回执格式无效"}
            except Exception as exc:
                err_box[0] = exc
            finally:
                with self._state_lock:
                    self._active_conns.discard(conn)
                try:
                    conn.close()
                except Exception:
                    pass

        worker = threading.Thread(target=_io, daemon=True)
        worker.start()
        deadline = time.monotonic() + req_timeout
        while worker.is_alive():
            if should_stop and should_stop():
                cancel_ev.set()
                self._abort_conn(conn_box[0])
                self.close(shutdown_timeout=0.25)
                self._abort_conn(conn_box[0])
                worker.join(timeout=0.25)
                return dict(
                    ok=False,
                    errorCode="cancelled",
                    status="stopped",
                    inputOccupied=False,
                    error="收到停止信号，已立即终止高权限桌面助手请求。",
                )
            if time.monotonic() > deadline:
                cancel_ev.set()
                self._abort_conn(conn_box[0])
                self.close(shutdown_timeout=0.25)
                self._abort_conn(conn_box[0])
                worker.join(timeout=0.25)
                return dict(
                    ok=False,
                    errorCode="elevated_timeout",
                    status="app_busy",
                    inputOccupied=False,
                    error="高权限桌面助手长时间无响应，已安全中止本次请求。",
                )
            worker.join(timeout=0.05)

        if err_box[0] is not None:
            if should_stop and should_stop():
                self.close(shutdown_timeout=0.25)
                return dict(
                    ok=False,
                    errorCode="cancelled",
                    status="stopped",
                    inputOccupied=False,
                    error="收到停止信号，已立即终止高权限桌面助手请求。",
                )
            self.close(shutdown_timeout=0.25)
            return dict(ok=False, errorCode="elevated_unreachable", error=f"高权限助手通信失败：{err_box[0]}")
        return result_box[0] or dict(ok=False, errorCode="elevated_empty", error="高权限助手未返回回执")

    def close(self, *, shutdown_timeout: float = 0.35) -> None:
        with self._state_lock:
            port = self._port
            token = self._token
            port_file = self._port_file
            conns = list(self._active_conns)
            self._active_conns.clear()
            self._port = None
            self._token = ""
            self._port_file = None
            self._bound_session_id = ""
            self._bound_run_id = ""
        for conn in conns:
            self._abort_conn(conn)
        if port is not None and token:
            self._send_shutdown(port, token, timeout=shutdown_timeout)
        if port_file:
            with suppress(OSError):
                port_file.with_suffix(".owner").unlink(missing_ok=True)
                port_file.unlink(missing_ok=True)


class HostDesktopBackend(DesktopBackend):
    """Windows 家庭版/专业版开箱即用的主桌面执行后端（独立子进程 + 按需 UAC 提权）。"""

    name = "host_desktop"
    isolated_input = False

    def __init__(self, python_exe: str | None = None) -> None:
        self._helper = _StdioHelperProcess(python_exe=python_exe)
        self._elevated = _ElevatedHelperSession(python_exe=python_exe)
        self._elev_lock = threading.Lock()
        self._elevated_hwnds: set[int] = set()

    def available(self) -> bool:
        return sys.platform == "win32"

    def owns_target(self, target_id: str) -> bool:
        return isinstance(target_id, str) and target_id.startswith("win:")

    def _parse_hwnd(self, target_id: str) -> int:
        return int(target_id.split("win:", 1)[1], 16)

    def _is_hwnd_elevated(self, hwnd: int) -> bool | None:
        """查询目标窗口所属进程是否运行在高完整性提权状态；无效或不可查时返回 None。"""
        if sys.platform != "win32" or not hwnd:
            return None
        try:
            import ctypes.wintypes as wt
            u32 = ctypes.windll.user32
            if not u32.IsWindow(wt.HWND(int(hwnd))):
                return None
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(wt.HWND(int(hwnd)), ctypes.byref(pid))
            if not pid.value:
                return None
            from .desktop_cu.win32_core import _is_process_elevated
            return _is_process_elevated(int(pid.value))
        except Exception:
            return None

    def mark_elevated_target(self, target_id_or_hwnd: str | int) -> None:
        try:
            hwnd = int(target_id_or_hwnd) if isinstance(target_id_or_hwnd, int) else self._parse_hwnd(str(target_id_or_hwnd))
        except Exception:
            return
        if hwnd > 0:
            with self._elev_lock:
                self._elevated_hwnds.add(hwnd)

    def _should_use_elevated(self, hwnd: int, *, explicit: bool = False) -> bool:
        if not self._elevated.active():
            return False
        if not self._elevated.matches_current_turn():
            self.close_elevated()
            return False
        if explicit:
            return True
        live_elev = self._is_hwnd_elevated(hwnd)
        if live_elev is True:
            with self._elev_lock:
                self._elevated_hwnds.add(int(hwnd))
            return True
        if live_elev is False:
            with self._elev_lock:
                self._elevated_hwnds.discard(int(hwnd))
            return False
        with self._elev_lock:
            return int(hwnd) in self._elevated_hwnds

    def enable_elevated(self, should_stop=None, *, target_id: str = "", session_id: str = "", run_id: str = "") -> dict:
        if not session_id or not run_id:
            try:
                from .tools import current_call
                cur = current_call() or {}
                if not session_id:
                    session_id = str(cur.get("sessionId") or "")
                if not run_id:
                    run_id = str(cur.get("runId") or "")
            except Exception:
                pass
        res = self._elevated.start_via_uac(should_stop=should_stop, session_id=session_id, run_id=run_id)
        if res.get("ok") and target_id:
            self.mark_elevated_target(target_id)
        return res

    def close_elevated(self) -> None:
        with self._elev_lock:
            self._elevated_hwnds.clear()
        self._elevated.close()

    def _dispatch(self, method: str, params: dict, *, use_elevated: bool = False, timeout: float = 15.0, should_stop=None) -> dict:
        if use_elevated and self._elevated.active():
            return self._elevated.call(method, params, timeout=timeout, should_stop=should_stop)
        return self._helper.call(method, params, timeout=timeout, should_stop=should_stop)

    def list_targets_with_status(self, query: str = "", include_minimized: bool = True, should_stop=None) -> tuple[list[dict], dict]:
        """枚举宿主机 Windows 窗口并显式透出诊断状态（绝不把助手崩溃/超时静默吞成空列表）。"""
        supported_actions = [
            "click", "click_at", "double_click", "right_click", "move", "drag",
            "scroll", "scroll_at", "scroll_read", "scroll_until", "restore", "restore_window",
            "move_window", "resize", "resize_window", "maximize", "maximize_window",
            "minimize", "minimize_window", "close", "close_window", "click_text",
            "double_click_text", "right_click_text", "context_menu", "invoke",
            "toggle", "set_value", "select", "expand", "collapse", "type_text",
            "paste_text", "press_key", "keypress", "hotkey", "wait_ms",
            "verify_input_text", "click_menu_item", "assert_changed", "sequence", "batch", "annotate",
        ]
        res = self._dispatch("list_windows", {"query": query, "include_minimized": include_minimized}, timeout=8.0, should_stop=should_stop)
        if not res.get("ok"):
            return [], dict(
                status="error",
                errorCode=str(res.get("errorCode") or "host_desktop_list_failed"),
                error=str(res.get("error") or "宿主机桌面窗口枚举失败"),
                supportedActions=supported_actions,
            )
        out = []
        with self._elev_lock:
            for item in res.get("targets") or []:
                item["isolatedInput"] = False
                hw = item.get("hwnd")
                if hw:
                    if item.get("elevated") is True:
                        self._elevated_hwnds.add(int(hw))
                    elif item.get("elevated") is False:
                        self._elevated_hwnds.discard(int(hw))
                out.append(item)
        total_visible = int(res.get("totalWindowCount") if res.get("totalWindowCount") is not None else len(out))
        st_name = (
            "ready" if out
            else ("filtered_empty" if (bool(str(query or "").strip()) and total_visible > 0) else "empty")
        )
        return out, dict(
            status=st_name,
            windowCount=len(out),
            totalWindowCount=total_visible,
            supportedActions=supported_actions,
        )

    def list_targets(self, query: str = "", include_minimized: bool = True, should_stop=None) -> list[dict]:
        items, _ = self.list_targets_with_status(query=query, include_minimized=include_minimized, should_stop=should_stop)
        return items

    def focus(self, target_id: str, payload: dict) -> dict:
        """更新或清除外部 Windows 窗口上的原生透明穿透模拟焦点层（带遮挡检测，绝不画到前台应用上）。"""
        if payload.get("clear") or not target_id:
            # 若 helper 子进程根本尚未启动，不要为了清除不存在的浮层而拉起子进程
            proc = self._helper._proc
            if proc is None or proc.poll() is not None:
                return dict(ok=True, cleared=True)
            return self._dispatch("clear_focus_overlay", {}, timeout=3.0)
        try:
            hwnd = self._parse_hwnd(target_id)
        except Exception:
            return dict(ok=False, errorCode="invalid_target")
        return self._dispatch("set_focus_overlay", {"hwnd": hwnd, **payload}, timeout=3.0)

    def capture_monitor_frame(self, target_id: str, *, max_width: int = 784) -> dict:
        """为实时监看小窗直接抓取单窗画面（进程内纯只读 GDI，跨 HTTP/任务进程可用、不阻塞执行助手）。"""
        try:
            hwnd = self._parse_hwnd(target_id)
        except Exception:
            return dict(ok=False, errorCode="invalid_target", error="无效的桌面窗口标识")
        live_res = COOP.capture_window_live_frame(hwnd, max_width=int(max_width or 784))
        if live_res.get("ok") or live_res.get("errorCode") in {"window_closed", "window_minimized"}:
            return live_res
        if self._should_use_elevated(hwnd):
            return self._elevated.call(
                "capture_frame",
                {"hwnd": hwnd, "max_width": int(max_width or 784)},
                timeout=3.0,
            )
        return live_res

    def get_window_rect(self, target_id: str, *, should_stop=None) -> dict:
        """轻量查询宿主机窗口尺寸与外框（不走 UIA 遍历、不写快照缓存）。"""
        try:
            hwnd = self._parse_hwnd(target_id)
        except Exception:
            return dict(ok=False, errorCode="invalid_target", error=f"无效的桌面窗口标识：{target_id}")
        use_elev = self._should_use_elevated(hwnd)
        res = self._dispatch("get_window_rect", {"hwnd": hwnd}, use_elevated=use_elev, timeout=4.0, should_stop=should_stop)
        if isinstance(res, dict):
            res.setdefault("targetId", target_id)
            res.setdefault("executionBackend", self.name)
        return res

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        should_stop=None,
    ) -> dict:
        """执行宿主机 Windows 窗口管理原语（move/resize/maximize/minimize/restore/close），不写快照缓存、不侵占键鼠。"""
        try:
            hwnd = self._parse_hwnd(target_id)
        except Exception:
            return dict(ok=False, errorCode="invalid_target", error=f"无效的桌面窗口标识：{target_id}")
        use_elev = self._should_use_elevated(hwnd)
        params: dict = {"hwnd": hwnd, "action": str(action or "").strip().lower()}
        if x is not None:
            params["x"] = int(x)
        if y is not None:
            params["y"] = int(y)
        if width is not None:
            params["width"] = int(width)
        if height is not None:
            params["height"] = int(height)
        res = self._dispatch("manage_window", params, use_elevated=use_elev, timeout=6.0, should_stop=should_stop)
        if isinstance(res, dict):
            res.setdefault("targetId", target_id)
            res.setdefault("executionBackend", self.name)
            res.setdefault("isolatedInput", False)
            res.setdefault("inputOccupied", False)
        return res

    def restore_window(self, target_id: str, *, should_stop=None) -> dict:
        """还原处于最小化状态的宿主机 Windows 窗口（SW_RESTORE），不侵占键鼠。"""
        try:
            hwnd = self._parse_hwnd(target_id)
        except Exception:
            return dict(ok=False, errorCode="invalid_target", error=f"无效的桌面窗口标识：{target_id}")
        use_elev = self._should_use_elevated(hwnd)
        res = self._dispatch("restore_window", {"hwnd": hwnd}, use_elevated=use_elev, timeout=6.0, should_stop=should_stop)
        if isinstance(res, dict):
            res.setdefault("targetId", target_id)
            res.setdefault("executionBackend", self.name)
            res.setdefault("isolatedInput", False)
        return res

    def observe(self, target_id: str, **kwargs) -> dict:
        hwnd = self._parse_hwnd(target_id)
        use_elev = self._should_use_elevated(hwnd, explicit=bool(kwargs.get("use_elevated")))
        obs_params: dict = {
            "hwnd": hwnd,
            "capture": kwargs.get("capture", "none"),
            "crop_bounds": kwargs.get("crop_bounds"),
            "element_id": kwargs.get("element_id"),
            "max_nodes": int(kwargs.get("max_nodes") or 160),
            "text_offset": int(kwargs.get("text_offset") or 0),
            "max_text_chars": int(kwargs.get("max_text_chars") or 6000),
            "ocr": str(kwargs.get("ocr") or "auto"),
            "zoom_scale": kwargs.get("zoom_scale"),
        }
        if kwargs.get("max_long_edge") is not None:
            obs_params["max_long_edge"] = int(kwargs["max_long_edge"])
        if kwargs.get("image_format") is not None:
            obs_params["image_format"] = str(kwargs["image_format"])
        if kwargs.get("fresh"):
            obs_params["fresh"] = True
        res = self._dispatch(
            "observe_window",
            obs_params,
            use_elevated=use_elev,
            timeout=float(kwargs.get("timeout") or 15.0),
            should_stop=kwargs.get("should_stop"),
        )
        if isinstance(res, dict):
            if res.get("elevated") is True or res.get("errorCode") == "elevated_target":
                with self._elev_lock:
                    self._elevated_hwnds.add(int(hwnd))
            elif res.get("ok") and res.get("elevated") is False:
                with self._elev_lock:
                    self._elevated_hwnds.discard(int(hwnd))
        return res

    def act(self, target_id: str, **kwargs) -> dict:
        hwnd = self._parse_hwnd(target_id)
        use_elev = self._should_use_elevated(hwnd, explicit=bool(kwargs.get("use_elevated")))
        action_l = str(kwargs.get("action") or "").strip().lower()
        coop_on = bool(kwargs.get("cooperative", True))
        coop_extra = {
            "cooperative": coop_on,
            "auto_foreground": bool(kwargs.get("auto_foreground", coop_on)),
            "restore_focus": bool(kwargs.get("restore_focus", coop_on)),
            "check_occlusion": bool(kwargs.get("check_occlusion", True)),
            "verify_visual_change": bool(kwargs.get("verify_visual_change", True)),
            "notice_ms": kwargs.get("notice_ms"),
            "idle_wait_ms": kwargs.get("idle_wait_ms"),
            "typing_idle_ms": kwargs.get("typing_idle_ms"),
            "max_wait_ms": kwargs.get("max_wait_ms"),
            "max_yields": kwargs.get("max_yields"),
            "status_path": str(kwargs.get("status_path") or ""),
        }
        if action_l in {"click_text", "double_click_text", "right_click_text"}:
            eff_type = str(kwargs.get("type_text") or "")
            eff_enter = bool(kwargs.get("press_enter", False))
            raw_verify = kwargs.get("verify_before_enter")
            eff_verify = (bool(eff_enter and eff_type) if raw_verify is None else bool(raw_verify))
            return self._dispatch(
                "act_click_text",
                {
                    "hwnd": hwnd,
                    "action": action_l,
                    "text": str(kwargs.get("text") or kwargs.get("anchor_text") or kwargs.get("name") or ""),
                    "type_text": eff_type,
                    "press_enter": eff_enter,
                    "select_all": bool(kwargs.get("select_all", False)),
                    "input_method": str(kwargs.get("input_method") or "auto"),
                    "verify_before_enter": eff_verify,
                    "menu_item": str(kwargs.get("menu_item") or ""),
                    "region_bounds": kwargs.get("region_bounds"),
                    "occurrence": kwargs.get("occurrence"),
                    "exact": bool(kwargs.get("exact", False)),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                    "check_active_user_input": bool(kwargs.get("check_active_user_input", True)),
                    "enable_physical_brake": bool(kwargs.get("enable_physical_brake", True)),
                    **coop_extra,
                },
                use_elevated=use_elev,
                timeout=float(kwargs.get("timeout") or 30.0),
                should_stop=kwargs.get("should_stop"),
            )
        if action_l in {"scroll_read", "scroll_until"}:
            req_pages = int(kwargs.get("pages") or 3)
            default_timeout = max(50.0, min(120.0, float(req_pages) * 6.5))
            return self._dispatch(
                "act_scroll_read",
                {
                    "hwnd": hwnd,
                    "direction": str(kwargs.get("direction") or kwargs.get("value") or "up"),
                    "pages": req_pages,
                    "stop_text": str(kwargs.get("stop_text") or ""),
                    "stop_regex": str(kwargs.get("stop_regex") or ""),
                    "region_bounds": kwargs.get("region_bounds"),
                    "element_id": str(kwargs.get("element_id") or ""),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "wheel_delta": kwargs.get("delta"),
                    "settle_ms": int(kwargs.get("settle_ms") or 260),
                    "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                    "try_background_wheel": bool(kwargs.get("try_background_wheel", True)),
                    "check_active_user_input": bool(kwargs.get("check_active_user_input", True)),
                    "enable_physical_brake": bool(kwargs.get("enable_physical_brake", True)),
                    **coop_extra,
                },
                use_elevated=use_elev,
                timeout=float(kwargs.get("timeout") or default_timeout),
                should_stop=kwargs.get("should_stop"),
            )
        if kwargs.get("input_steps"):
            return self._dispatch(
                "act_input",
                {
                    "hwnd": hwnd,
                    "steps": kwargs["input_steps"],
                    "relative_to_window": bool(kwargs.get("relative_to_window", True)),
                    "check_active_user_input": bool(kwargs.get("check_active_user_input", True)),
                    "enable_physical_brake": bool(kwargs.get("enable_physical_brake", True)),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "anchor_text": str(kwargs.get("anchor_text") or ""),
                    "region_bounds": kwargs.get("region_bounds"),
                    "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                    **coop_extra,
                },
                use_elevated=use_elev,
                timeout=float(kwargs.get("timeout") or 45.0),
                should_stop=kwargs.get("should_stop"),
            )
        return self._dispatch(
            "act_uia",
            {
                "hwnd": hwnd,
                "action": kwargs.get("action", ""),
                "snapshot_version": kwargs.get("snapshot_version", ""),
                "element_id": kwargs.get("element_id", ""),
                "aid": kwargs.get("aid", ""),
                "name": kwargs.get("name", ""),
                "value": kwargs.get("value", ""),
            },
            use_elevated=use_elev,
            timeout=float(kwargs.get("timeout") or 12.0),
            should_stop=kwargs.get("should_stop"),
        )

    def close(self) -> None:
        self.close_elevated()
        self._helper.kill()

    def shutdown(self) -> None:
        self.close()


# ─────────────────────────── 2b. macOS 原生 Swift 桌面后端（M4.1/M4.2） ───────────────────────────

class _MacHelperSession:
    """长驻原生 Swift 助手（`bin/modot-mac-desktop`），支持请求 ID 多路复用、同应用串行与跨应用并发。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._reader: threading.Thread | None = None
        self._compiled_cache: Path | None = None

    def _resolve_binary(self) -> tuple[Path | None, str | None]:
        env_bin = os.environ.get("MODOT_MAC_DESKTOP_BIN")
        if env_bin:
            p = Path(env_bin)
            if p.is_file() and os.access(p, os.X_OK):
                return p, None
            return None, f"MODOT_MAC_DESKTOP_BIN 不可执行：{env_bin}"
        app_bin = W.P.app_root() / "bin" / "modot-mac-desktop"
        if app_bin.is_file() and os.access(app_bin, os.X_OK):
            return app_bin, None
        swift_src = W.P.app_root() / "bin" / "modot-mac-desktop.swift"
        if not swift_src.is_file():
            return None, "缺少 macOS 原生桌面助手源码 bin/modot-mac-desktop.swift"
        if sys.platform != "darwin":
            return None, "仅在 macOS 上支持原生桌面助手"
        if self._compiled_cache and self._compiled_cache.is_file() and os.access(self._compiled_cache, os.X_OK):
            return self._compiled_cache, None
        swiftc = "/usr/bin/swiftc"
        if not os.access(swiftc, os.X_OK):
            return None, "找不到 /usr/bin/swiftc，请先安装 Xcode Command Line Tools（xcode-select --install）"
        digest = hashlib.sha256(swift_src.read_bytes()).hexdigest()[:16]
        cache_dir = PATHS.user_cache_base() / "Modot" / "bin"
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_bin = cache_dir / f"modot-mac-desktop-{digest}"
        if out_bin.is_file() and os.access(out_bin, os.X_OK):
            self._compiled_cache = out_bin
            return out_bin, None
        tmp_bin = cache_dir / f".modot-mac-desktop-{digest}.{os.getpid()}.tmp"
        try:
            with tempfile.TemporaryDirectory(prefix="modot-cli-main-") as cli_tmp:
                cli_main = Path(cli_tmp) / "main.swift"
                cli_main.write_text("runMacDesktopCLI()\n", encoding="utf-8")
                proc = subprocess.run(
                    [
                        swiftc, "-swift-version", "5", "-O",
                        "-framework", "Foundation", "-framework", "AppKit",
                        "-framework", "ApplicationServices", "-framework", "CoreGraphics",
                        "-framework", "CoreImage", "-framework", "CoreMedia", "-framework", "CoreVideo",
                        "-framework", "ImageIO", "-framework", "QuartzCore", "-framework", "ScreenCaptureKit",
                        "-framework", "UniformTypeIdentifiers", "-framework", "Vision",
                        "-o", str(tmp_bin), str(swift_src), str(cli_main),
                    ],
                    capture_output=True, text=True, timeout=90,
                )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()[:400]
                return None, f"编译 macOS 原生桌面助手失败：{detail}"
            os.chmod(tmp_bin, 0o755)
            os.replace(tmp_bin, out_bin)
            self._compiled_cache = out_bin
            return out_bin, None
        except (OSError, subprocess.SubprocessError) as exc:
            try:
                tmp_bin.unlink(missing_ok=True)
            except OSError:
                pass
            return None, f"无法准备 macOS 原生桌面助手：{exc}"

    def _fail_all_pending(self, error_msg: str) -> None:
        with self._lock:
            items = list(self._pending.values())
            self._pending.clear()
        for ev, box in items:
            if not box:
                box.append(dict(ok=False, errorCode="helper_exited", error=error_msg))
            ev.set()

    def _read_loop(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                req_id = msg.get("id")
                if not req_id:
                    continue
                with self._lock:
                    entry = self._pending.pop(req_id, None)
                if entry is not None:
                    ev, box = entry
                    box.append(msg.get("result") if isinstance(msg.get("result"), dict) else dict(ok=False, error="invalid_helper_reply"))
                    ev.set()
        except Exception:
            pass
        finally:
            self._fail_all_pending("macOS 桌面助手连接已断开")

    def _ensure_started(self) -> tuple[subprocess.Popen | None, str | None]:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc, None
        binary, err = self._resolve_binary()
        if binary is None:
            return None, err
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc, None
            try:
                proc = subprocess.Popen(
                    [str(binary)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=False,
                )
            except OSError as exc:
                return None, f"无法启动 macOS 原生桌面助手：{exc}"
            self._proc = proc
            reader = threading.Thread(target=self._read_loop, args=(proc,), name="mac-desktop-helper-reader", daemon=True)
            reader.start()
            self._reader = reader
            return proc, None

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        proc, err = self._ensure_started()
        if proc is None:
            return dict(ok=False, errorCode="mac_desktop_helper_unavailable", error=err or "macOS 桌面助手不可用")
        req_id = uuid.uuid4().hex[:16]
        ev = threading.Event()
        box: list = []
        with self._lock:
            self._pending[req_id] = (ev, box)
        payload = (json.dumps({"id": req_id, "method": method, "params": params or {}}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            with self._write_lock:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.flush()
        except OSError as exc:
            with self._lock:
                self._pending.pop(req_id, None)
            self.kill()
            return dict(ok=False, errorCode="helper_write_failed", error=f"向 macOS 桌面助手发送请求失败：{exc}")

        deadline = time.monotonic() + float(timeout or 15.0)
        while not ev.is_set():
            if should_stop and should_stop():
                with self._lock:
                    self._pending.pop(req_id, None)
                self.kill()
                return dict(ok=False, errorCode="stopped", status="stopped", error="收到停止信号，已中止 macOS 桌面操作。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                with self._lock:
                    self._pending.pop(req_id, None)
                if method in {"observe_window", "act_click_text", "act_scroll_read"}:
                    return dict(
                        ok=False,
                        errorCode="timeout",
                        retryable=True,
                        error=(
                            f"macOS 桌面操作（{method}）超时。"
                            "若为首次调用 Apple Vision 本地 OCR，系统可能正在冷加载识别模型，请稍后重试一次。"
                        ),
                    )
                return dict(ok=False, errorCode="timeout", error=f"macOS 桌面操作（{method}）超时。")
            ev.wait(timeout=min(0.05, remaining))
        return box[0] if box else dict(ok=False, errorCode="helper_empty", error="macOS 桌面助手未返回有效结果")

    def kill(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
        self._fail_all_pending("macOS 桌面助手已停止")


class _ElectronMacBridge:
    """直连 Electron 主进程 `/mac-desktop/*` 鉴权回环桥（复用 `browser-cdp-bridge.json`），让 macOS 原生能力在 `Modot.app` 同 PID 内执行。"""

    def _bridge_meta(self) -> dict | None:
        path = W.P.data_root() / "runs" / "workbench" / "browser-cdp-bridge.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("port") and data.get("token"):
                return data
        except (OSError, ValueError):
            return None
        return None

    def available(self) -> bool:
        return self._bridge_meta() is not None

    def call(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> dict:
        meta = self._bridge_meta()
        if not meta:
            return dict(ok=False, errorCode="electron_bridge_unavailable", error="Electron 主进程桌面桥接未就绪")
        url = f"http://127.0.0.1:{int(meta['port'])}/mac-desktop/call"
        body = json.dumps({"method": str(method or ""), "params": params or {}}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Browser-Token": str(meta["token"]),
            },
            method="POST",
        )
        ev = threading.Event()
        box: list = []

        def _worker():
            try:
                with urllib.request.urlopen(req, timeout=max(2.0, float(timeout or 15.0))) as resp:
                    parsed = json.loads(resp.read().decode("utf-8"))
                    box.append(parsed if isinstance(parsed, dict) else dict(ok=False, errorCode="invalid_bridge_reply", error="主进程桌面桥返回格式无效"))
            except urllib.error.HTTPError as err:
                try:
                    detail = json.loads(err.read().decode("utf-8"))
                except Exception:
                    detail = {"error": str(err)}
                box.append(dict(
                    ok=False,
                    errorCode=str(detail.get("errorCode") or ("electron_bridge_not_found" if err.code == 404 else "electron_bridge_error")),
                    error=str(detail.get("error") or err),
                ))
            except Exception as exc:
                if isinstance(getattr(exc, "reason", exc), TimeoutError) or isinstance(exc, TimeoutError):
                    box.append(dict(
                        ok=False,
                        errorCode="timeout",
                        retryable=method in {"observe_window", "act_click_text", "act_scroll_read"},
                        error=f"macOS 桌面操作（{method}）超时。",
                    ))
                else:
                    box.append(dict(ok=False, errorCode="electron_bridge_unreachable", error=f"连接 Electron 主进程桌面桥失败：{exc}"))
            finally:
                ev.set()

        th = threading.Thread(target=_worker, name="mac-electron-bridge-call", daemon=True)
        th.start()
        deadline = time.monotonic() + max(2.0, float(timeout or 15.0)) + 1.0
        while not ev.is_set():
            if should_stop and should_stop():
                return dict(ok=False, errorCode="stopped", status="stopped", error="收到停止信号，已中止 macOS 桌面操作。")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return dict(
                    ok=False,
                    errorCode="timeout",
                    retryable=method in {"observe_window", "act_click_text", "act_scroll_read"},
                    error=f"macOS 桌面操作（{method}）超时。",
                )
            ev.wait(timeout=min(0.05, remaining))
        return box[0] if box else dict(ok=False, errorCode="electron_bridge_empty", error="主进程桌面桥未返回结果")


class MacHostDesktopBackend(DesktopBackend):
    """macOS 外置应用窗口后端：优先直连 Modot.app 主进程原生桥（同 PID 持久 SCStream / AX / Vision），无桌面壳时回退独立 Swift 助手。"""

    name = "mac_host_desktop"
    isolated_input = False

    def __init__(self, helper: _MacHelperSession | None = None, electron_bridge: _ElectronMacBridge | None = None):
        self._explicit_helper = helper is not None
        self._helper = helper or _MacHelperSession()
        self._electron_bridge = electron_bridge if electron_bridge is not None else _ElectronMacBridge()
        self._pid_locks_guard = threading.Lock()
        self._pid_locks: dict[int, threading.Lock] = {}
        self._ocr_warmed = False

    def _use_electron_bridge(self) -> bool:
        if self._explicit_helper or os.environ.get("MODOT_MAC_DESKTOP_BIN"):
            return False
        return bool(self._electron_bridge and self._electron_bridge.available())

    def _call_native(self, method: str, params: dict | None = None, *, timeout: float = 15.0, should_stop=None) -> tuple[dict, str]:
        if self._use_electron_bridge():
            res = self._electron_bridge.call(method, params, timeout=timeout, should_stop=should_stop)
            fallback_codes = {
                "electron_bridge_unavailable",
                "electron_bridge_unreachable",
                "electron_bridge_not_found",
                "mac_native_addon_unavailable",
            }
            if res.get("errorCode") not in fallback_codes:
                return res, "electron_in_process"
        return self._helper.call(method, params, timeout=timeout, should_stop=should_stop), "cli_subprocess"

    def _note_ocr_warmed(self, res: dict) -> dict:
        if isinstance(res, dict) and (res.get("ocrEngine") == "apple_vision" or "ocrLineCount" in res):
            self._ocr_warmed = True
        return res

    def available(self) -> bool:
        return sys.platform == "darwin"

    def owns_target(self, target_id: str) -> bool:
        return isinstance(target_id, str) and target_id.startswith("mac:")

    @staticmethod
    def parse_target(target_id: str) -> tuple[int, int]:
        raw = str(target_id or "")
        if not raw.startswith("mac:"):
            raise ValueError(f"invalid mac target: {target_id}")
        parts = raw.split(":")
        if len(parts) != 3:
            raise ValueError(f"invalid mac target: {target_id}")
        pid = int(parts[1])
        win_num = int(parts[2])
        if pid <= 0 or win_num <= 0:
            raise ValueError(f"invalid mac target: {target_id}")
        return pid, win_num

    def _pid_lock(self, pid: int) -> threading.Lock:
        with self._pid_locks_guard:
            lock = self._pid_locks.get(pid)
            if lock is None:
                lock = threading.Lock()
                self._pid_locks[pid] = lock
            return lock

    @staticmethod
    def capabilities_from_permissions(perms: dict | None) -> dict:
        p = perms if isinstance(perms, dict) else {}
        ax_ok = bool(p.get("accessibility"))
        sc_ok = bool(p.get("screenRecording"))
        return {
            "canListWindows": True,
            "canObserveControls": ax_ok,
            "canBackgroundControl": ax_ok,
            "canCaptureAndOcr": sc_ok,
            "canLiveMonitor": sc_ok,
        }

    def permissions(self) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持查询辅助功能与屏幕录制权限")
        res, _ = self._call_native("permissions", {}, timeout=5.0)
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    def request_permission(self, kind: str = "accessibility", *, open_settings: bool = False) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持请求辅助功能与屏幕录制权限")
        res, _ = self._call_native(
            "request_permission",
            {"kind": str(kind or "accessibility"), "open_settings": bool(open_settings)},
            timeout=8.0,
        )
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    def open_permission_settings(self, kind: str = "accessibility") -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持打开系统隐私设置")
        res, _ = self._call_native("open_permission_settings", {"kind": str(kind or "accessibility")}, timeout=5.0)
        if res.get("ok") and isinstance(res.get("permissions"), dict):
            res["capabilities"] = self.capabilities_from_permissions(res["permissions"])
        return res

    @staticmethod
    def _normalize_window_meta(item: dict) -> dict:
        """保留并对齐 macOS 单窗显示缩放与 Space/全屏/最小化元数据，不裁剪原生字段。"""
        if not isinstance(item, dict):
            return item
        if "isMinimized" in item and "minimized" not in item:
            item["minimized"] = bool(item["isMinimized"])
        elif "minimized" in item and "isMinimized" not in item:
            item["isMinimized"] = bool(item["minimized"])
        return item

    @classmethod
    def _normalize_act_result(cls, res: dict) -> dict:
        """保留并补齐 macOS 协作让路/刹车中断与窗口状态字段，不裁剪原生字段。"""
        if not isinstance(res, dict):
            return res
        cls._normalize_window_meta(res)
        err_code = str(res.get("errorCode") or "")
        if err_code == "user_reclaimed_mouse" and "yieldReason" not in res:
            res["yieldReason"] = "user_reclaimed_mouse"
        elif err_code == "user_pressed_esc" and "abortReason" not in res:
            res["abortReason"] = "user_pressed_esc"
        elif err_code == "user_busy_timeout" and "yieldReason" not in res:
            res["yieldReason"] = "user_busy_timeout"
        if res.get("yieldReason") or res.get("abortReason") or err_code in {
            "user_reclaimed_mouse",
            "user_pressed_esc",
            "user_busy_timeout",
        }:
            res.setdefault("interrupted", True)
            res.setdefault("reclaimedByUser", True)
        return res

    @staticmethod
    def _build_cooperative_params(kwargs: dict, *, coop_on: bool) -> dict:
        """构造传递给 Swift MacCooperativeBrake 的协作空闲检测与物理刹车选项。"""
        if "respect_user_idle" in kwargs and kwargs["respect_user_idle"] is not None:
            respect_idle = bool(kwargs["respect_user_idle"])
        elif "check_active_user_input" in kwargs and kwargs["check_active_user_input"] is not None:
            respect_idle = bool(kwargs["check_active_user_input"])
        else:
            respect_idle = bool(coop_on)
        enable_brake = (
            bool(kwargs["enable_physical_brake"])
            if ("enable_physical_brake" in kwargs and kwargs["enable_physical_brake"] is not None)
            else bool(coop_on)
        )
        out: dict = {
            "cooperative": bool(coop_on),
            "respect_user_idle": respect_idle,
            "enable_physical_brake": enable_brake,
        }
        mouse_idle = kwargs.get("mouse_idle_ms")
        if mouse_idle is None:
            mouse_idle = kwargs.get("idle_wait_ms")
        if mouse_idle is not None:
            out["mouse_idle_ms"] = int(mouse_idle)
        key_idle = kwargs.get("key_idle_ms")
        if key_idle is None:
            key_idle = kwargs.get("typing_idle_ms")
        if key_idle is not None:
            out["key_idle_ms"] = int(key_idle)
        if kwargs.get("max_wait_ms") is not None:
            out["max_wait_ms"] = int(kwargs["max_wait_ms"])
        return out

    def list_targets_with_status(self, query: str = "", include_minimized: bool = True) -> tuple[list[dict], dict]:
        if not self.available():
            return [], dict(status="unavailable", error="非 macOS 平台")
        res, _ = self._call_native(
            "list_targets",
            {"query": str(query or ""), "include_minimized": bool(include_minimized)},
            timeout=8.0,
        )
        if not res.get("ok"):
            return [], dict(status="error", error=str(res.get("error") or "枚举 macOS 窗口失败"))
        items = [self._normalize_window_meta(item) for item in list(res.get("targets") or [])]
        perms = res.get("permissions") or {}
        caps = self.capabilities_from_permissions(perms)
        ax_ok = bool(perms.get("accessibility"))
        sc_ok = bool(perms.get("screenRecording"))
        adhoc_tip = ""
        if perms.get("isAdhoc"):
            app_path = str(perms.get("appPath") or "当前 Modot.app")
            adhoc_tip = f"（当前为本机 ad-hoc 签名：若系统设置里已显示开启但仍无效，请先选中旧条目点「−」删除，再点「+」添加 {app_path} 并重启 Modot。）"
        if not ax_ok and not sc_ok:
            st = dict(
                status="permissions_missing",
                permissions=perms,
                capabilities=caps,
                error="尚未授予 Modot「辅助功能」与「屏幕录制」权限，请在「设置 → 权限」或系统设置中完成两步授权。" + adhoc_tip,
            )
        elif not ax_ok:
            st = dict(
                status="accessibility_missing",
                permissions=perms,
                capabilities=caps,
                error="当前已可单窗截屏、Vision OCR 与小窗监看（仅可看，不能后台点击）；开启「辅助功能」后即可读取控件树并纯后台操控。" + adhoc_tip,
            )
        elif not sc_ok:
            st = dict(
                status="screen_recording_missing",
                permissions=perms,
                capabilities=caps,
                error="当前已可读控件树并执行纯后台点击；开启「屏幕录制」后可启用单窗截屏、Vision OCR 与小窗实时监看。" + adhoc_tip,
            )
        else:
            st = dict(status="ready" if items else "empty", permissions=perms, capabilities=caps)
        return items, st

    def list_targets(self, query: str = "", include_minimized: bool = True) -> list[dict]:
        items, _ = self.list_targets_with_status(query=query, include_minimized=include_minimized)
        return items

    _WINDOW_MANAGE_ALIASES = {
        "move": "move",
        "move_window": "move",
        "resize": "resize",
        "resize_window": "resize",
        "maximize": "maximize",
        "maximize_window": "maximize",
        "minimize": "minimize",
        "minimize_window": "minimize",
        "restore": "restore",
        "restore_window": "restore",
        "close": "close",
        "close_window": "close",
    }

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x=None,
        y=None,
        width=None,
        height=None,
        should_stop=None,
    ) -> dict:
        """通过 macOS Accessibility 原语执行 move / resize / maximize / minimize / restore / close。"""
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        raw_action = str(action or "").strip().lower()
        norm_action = self._WINDOW_MANAGE_ALIASES.get(raw_action)
        if not norm_action:
            return dict(
                ok=False,
                errorCode="invalid_action",
                action=raw_action,
                targetId=target_id,
                executionBackend=self.name,
                isolatedInput=False,
                error=f"不支持的窗口管理动作：{action}",
            )
        params: dict = {
            "pid": pid,
            "windowNumber": win_num,
            "action": norm_action,
        }
        if x is not None:
            params["x"] = float(x)
        if y is not None:
            params["y"] = float(y)
        if width is not None:
            params["width"] = float(width)
        if height is not None:
            params["height"] = float(height)
        with self._pid_lock(pid):
            res, _ = self._call_native("manage_window", params, timeout=8.0, should_stop=should_stop)
        if not isinstance(res, dict):
            return dict(
                ok=False,
                errorCode="invalid_helper_reply",
                action=norm_action,
                targetId=target_id,
                executionBackend=self.name,
                isolatedInput=False,
                error="macOS 窗口管理未返回有效结果",
            )
        res = dict(res)
        res.setdefault("targetId", target_id)
        res.setdefault("action", norm_action)
        res.setdefault("executionBackend", self.name)
        res.setdefault("isolatedInput", False)
        res.setdefault("inputOccupied", False)
        res.setdefault("focusStolenByApp", False)
        rect = res.get("rect")
        if isinstance(rect, list) and len(rect) >= 4:
            res["rect"] = dict(
                x=int(round(rect[0])),
                y=int(round(rect[1])),
                width=int(round(rect[2])),
                height=int(round(rect[3])),
            )
        elif isinstance(rect, dict):
            if "width" not in rect and "w" in rect:
                rect = dict(rect, width=rect["w"])
            if "height" not in rect and "h" in rect:
                rect = dict(rect, height=rect["h"])
            res["rect"] = rect
        elif isinstance(res.get("windowBounds"), dict):
            wb = res["windowBounds"]
            res["rect"] = dict(
                x=int(wb.get("x") or 0),
                y=int(wb.get("y") or 0),
                width=int(wb.get("width") if wb.get("width") is not None else (wb.get("w") or 0)),
                height=int(wb.get("height") if wb.get("height") is not None else (wb.get("h") or 0)),
            )
        return res

    def restore_window(self, target_id: str, *, should_stop=None) -> dict:
        """通过 Accessibility 取消最小化并抬升 macOS 目标窗口。"""
        return self.manage_window(target_id, "restore", should_stop=should_stop)

    @staticmethod
    def _should_retry_sck_capture(res: dict | None) -> bool:
        if not isinstance(res, dict):
            return False
        if res.get("sckTimedOut"):
            return True
        code = str(res.get("errorCode") or "")
        if code in {"screen_capture_timeout", "capture_blank_frame"}:
            return True
        cap_err = str(res.get("captureError") or "")
        return cap_err.startswith("screen_capture_timeout") or cap_err == "capture_blank_frame"

    def capture_monitor_frame(self, target_id: str, *, max_width: int = 784) -> dict:
        if not self.available():
            return dict(ok=False, errorCode="unsupported_platform", error="非 macOS 平台")
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        res, _ = self._call_native(
            "capture_frame",
            {"pid": pid, "windowNumber": win_num, "max_width": int(max_width or 784)},
            timeout=6.0,
        )
        return self._normalize_window_meta(res)

    def get_window_rect(self, target_id: str, *, should_stop=None) -> dict:
        """轻量查询 macOS 窗口尺寸与外框（不遍历 AX 控件树、不写入快照缓存）。"""
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        res, _ = self._call_native(
            "get_window_rect",
            {"pid": pid, "windowNumber": win_num},
            timeout=4.0,
            should_stop=should_stop,
        )
        if isinstance(res, dict):
            res.setdefault("targetId", target_id)
            res.setdefault("executionBackend", self.name)
            self._normalize_window_meta(res)
            if res.get("ok"):
                rect = res.get("rect")
                bounds = res.get("bounds")
                if not isinstance(rect, list) and isinstance(bounds, list) and len(bounds) >= 4:
                    rect = [int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])]
                    res["rect"] = rect
                elif not isinstance(rect, list) and isinstance(bounds, dict):
                    x0 = int(bounds.get("x") or 0)
                    y0 = int(bounds.get("y") or 0)
                    w0 = int(bounds.get("w") or bounds.get("width") or 0)
                    h0 = int(bounds.get("h") or bounds.get("height") or 0)
                    rect = [x0, y0, w0, h0]
                    res["rect"] = rect
                if isinstance(rect, list) and len(rect) >= 4:
                    x0, y0, w0, h0 = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
                    wb = dict(x=x0, y=y0, w=w0, h=h0)
                    res.setdefault("width", w0)
                    res.setdefault("height", h0)
                    res.setdefault("bounds", wb)
                    res.setdefault("windowBounds", wb)
                    res.setdefault("viewport", dict(width=w0, height=h0, w=w0, h=h0))
        return res

    def observe(self, target_id: str, **kwargs) -> dict:
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        capture_mode = str(kwargs.get("capture") or "none").strip().lower()
        ocr_mode = str(kwargs.get("ocr") or "auto").strip().lower()
        explicit_timeout = kwargs.get("timeout")
        if explicit_timeout is not None:
            timeout_sec = float(explicit_timeout)
        elif ocr_mode != "none" and not self._ocr_warmed:
            # First Apple Vision OCR cold load on macOS can take ~55-60s; subsequent calls are ~0.2s.
            timeout_sec = 90.0
        else:
            timeout_sec = 20.0
        should_stop = kwargs.get("should_stop")
        params = {
            "pid": pid,
            "windowNumber": win_num,
            "capture": capture_mode,
            "crop_bounds": kwargs.get("crop_bounds"),
            "element_id": str(kwargs.get("element_id") or ""),
            "max_nodes": int(kwargs.get("max_nodes") or 160),
            "text_offset": int(kwargs.get("text_offset") or 0),
            "max_text_chars": int(kwargs.get("max_text_chars") or 6000),
            "ocr": ocr_mode,
            "zoom_scale": kwargs.get("zoom_scale"),
        }
        if kwargs.get("max_long_edge") is not None:
            params["max_long_edge"] = int(kwargs["max_long_edge"])
        if kwargs.get("image_format"):
            params["image_format"] = str(kwargs["image_format"]).strip().lower()
        with self._pid_lock(pid):
            res, transport = self._call_native("observe_window", params, timeout=timeout_sec, should_stop=should_stop)
            if transport == "cli_subprocess" and (capture_mode != "none" or ocr_mode != "none") and self._should_retry_sck_capture(res):
                if not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("observe_window", params, timeout=timeout_sec, should_stop=should_stop)
            if isinstance(res, dict) and res.get("ok"):
                img = res.get("image") if isinstance(res.get("image"), dict) else None
                if img is not None:
                    for k in (
                        "imageWidth", "imageHeight",
                        "windowWidth", "windowHeight",
                        "imageScale",
                        "pointsPerPixel",
                        "displayBackingScale",
                        "mime",
                        "format",
                    ):
                        if k in img and k not in res:
                            res[k] = img[k]
                        elif k in res and k not in img:
                            img[k] = res[k]
                self._normalize_window_meta(res)
            return self._note_ocr_warmed(res)

    def act(self, target_id: str, **kwargs) -> dict:
        try:
            pid, win_num = self.parse_target(target_id)
        except ValueError as exc:
            return dict(ok=False, errorCode="invalid_target", error=str(exc))
        action_l = str(kwargs.get("action") or "").strip().lower()
        coop_on = bool(kwargs.get("cooperative", True))
        coop_params = self._build_cooperative_params(kwargs, coop_on=coop_on)
        should_stop = kwargs.get("should_stop")
        explicit_timeout = kwargs.get("timeout")
        with self._pid_lock(pid):
            if action_l in {"click_text", "double_click_text", "right_click_text"}:
                timeout_sec = float(explicit_timeout) if explicit_timeout is not None else (90.0 if not self._ocr_warmed else 30.0)
                eff_type = str(kwargs.get("type_text") or "")
                eff_enter = bool(kwargs.get("press_enter", False))
                raw_verify = kwargs.get("verify_before_enter")
                eff_verify = (bool(eff_enter and eff_type) if raw_verify is None else bool(raw_verify))
                params = {
                    "pid": pid,
                    "windowNumber": win_num,
                    "action": action_l,
                    "text": str(kwargs.get("text") or kwargs.get("anchor_text") or kwargs.get("name") or ""),
                    "type_text": eff_type,
                    "press_enter": eff_enter,
                    "select_all": bool(kwargs.get("select_all", False)),
                    "input_method": str(kwargs.get("input_method") or "auto"),
                    "verify_before_enter": eff_verify,
                    "region_bounds": kwargs.get("region_bounds"),
                    "occurrence": kwargs.get("occurrence"),
                    "exact": bool(kwargs.get("exact", False)),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    # macOS 严格不抢焦点策略：即使走视觉 OCR 兜底也默认禁止临时切前台，由原生侧优先 AX 坐标命中或定向后台投递
                    "auto_foreground": bool(kwargs.get("auto_foreground", False)),
                    "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                    "restore_focus": bool(kwargs.get("restore_focus", coop_on)),
                    "verify_visual_change": bool(kwargs.get("verify_visual_change", True)),
                    **coop_params,
                }
                res, transport = self._call_native("act_click_text", params, timeout=timeout_sec, should_stop=should_stop)
                if transport == "cli_subprocess" and not res.get("ok") and self._should_retry_sck_capture(res) and not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("act_click_text", params, timeout=timeout_sec, should_stop=should_stop)
                return self._normalize_act_result(self._note_ocr_warmed(res))
            if action_l in {"scroll_read", "scroll_until"}:
                timeout_sec = float(explicit_timeout) if explicit_timeout is not None else (90.0 if not self._ocr_warmed else 50.0)
                params = {
                    "pid": pid,
                    "windowNumber": win_num,
                    "direction": str(kwargs.get("direction") or kwargs.get("value") or "down"),
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "pages": int(kwargs.get("pages") or 3),
                    "region_bounds": kwargs.get("region_bounds"),
                    "wheel_delta": kwargs.get("delta"),
                    "settle_ms": int(kwargs.get("settle_ms") or 260),
                }
                res, transport = self._call_native("act_scroll_read", params, timeout=timeout_sec, should_stop=should_stop)
                if transport == "cli_subprocess" and not res.get("ok") and self._should_retry_sck_capture(res) and not (should_stop and should_stop()):
                    self._helper.kill()
                    res = self._helper.call("act_scroll_read", params, timeout=timeout_sec, should_stop=should_stop)
                return self._normalize_act_result(self._note_ocr_warmed(res))
            if kwargs.get("input_steps"):
                res, _ = self._call_native(
                    "act_input",
                    {
                        "pid": pid,
                        "windowNumber": win_num,
                        "steps": kwargs["input_steps"],
                        "relative_to_window": bool(kwargs.get("relative_to_window", True)),
                        "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                        "restore_cursor": bool(kwargs.get("restore_cursor", True)),
                        "restore_focus": bool(kwargs.get("restore_focus", coop_on)),
                        "force_foreground": bool(kwargs.get("force_foreground", False)),
                        **coop_params,
                    },
                    timeout=float(kwargs.get("timeout") or 45.0),
                    should_stop=should_stop,
                )
                return self._normalize_act_result(res)
            res, _ = self._call_native(
                "act_ax",
                {
                    "pid": pid,
                    "windowNumber": win_num,
                    "action": action_l,
                    "snapshot_version": str(kwargs.get("snapshot_version") or ""),
                    "element_id": str(kwargs.get("element_id") or ""),
                    "aid": str(kwargs.get("aid") or ""),
                    "name": str(kwargs.get("name") or ""),
                    "value": str(kwargs.get("value") or ""),
                },
                timeout=float(kwargs.get("timeout") or 15.0),
                should_stop=should_stop,
            )
            return self._normalize_act_result(res)

    def focus(self, target_id: str, payload: dict) -> dict:
        if not self.available():
            return dict(ok=True, skipped=True)
        if isinstance(payload, dict) and payload.get("raise") and target_id:
            try:
                pid, win_num = self.parse_target(target_id)
            except ValueError:
                return dict(ok=True, skipped=True)
            params: dict = {"pid": pid, "windowNumber": win_num, "raise": True}
            if "respect_user_idle" in payload and payload["respect_user_idle"] is not None:
                params["respect_user_idle"] = bool(payload["respect_user_idle"])
            for k in ("mouse_idle_ms", "idle_wait_ms", "key_idle_ms", "typing_idle_ms", "max_wait_ms"):
                if payload.get(k) is not None:
                    params[k] = int(payload[k])
            res, _ = self._call_native(
                "focus",
                params,
                timeout=8.0 if params.get("respect_user_idle") else 3.0,
            )
            return self._normalize_act_result(res)
        return dict(ok=True, skipped=True)

    def close(self) -> None:
        self._ocr_warmed = False
        self._helper.kill()

    def shutdown(self) -> None:
        self.close()


# ─────────────────────────── 3. 全局可插拔后端注册表 ───────────────────────────

_BACKENDS_LOCK = threading.Lock()
_BUILTIN_BROWSER = BuiltinBrowserCdpBackend()
_HOST_DESKTOP = HostDesktopBackend()
_MAC_HOST_DESKTOP = MacHostDesktopBackend()
_EXTRA_BACKENDS: dict[str, DesktopBackend] = {}
atexit.register(_HOST_DESKTOP.close)
atexit.register(_MAC_HOST_DESKTOP.close)


def register_backend(name: str, backend: DesktopBackend) -> None:
    """注册额外的可插拔桌面后端（如本地 VM / WSL2 虚拟屏 / Pro 子会话插件）。"""
    with _BACKENDS_LOCK:
        _EXTRA_BACKENDS[str(name)] = backend


def unregister_backend(name: str) -> DesktopBackend | None:
    with _BACKENDS_LOCK:
        return _EXTRA_BACKENDS.pop(str(name), None)


def host_backend() -> DesktopBackend:
    if sys.platform == "darwin":
        return _MAC_HOST_DESKTOP
    return _HOST_DESKTOP


def mac_host_backend() -> MacHostDesktopBackend:
    return _MAC_HOST_DESKTOP


def browser_backend() -> BuiltinBrowserCdpBackend:
    return _BUILTIN_BROWSER


def all_backends() -> list[DesktopBackend]:
    with _BACKENDS_LOCK:
        extras = list(_EXTRA_BACKENDS.values())
    return [_BUILTIN_BROWSER, *extras, _HOST_DESKTOP, _MAC_HOST_DESKTOP]


def resolve_backend(target_id: str) -> DesktopBackend | None:
    for backend in all_backends():
        if backend.owns_target(target_id):
            return backend
    return None


def clear_all_focus(*, exclude_backend: DesktopBackend | None = None) -> None:
    """清除各后端的模拟焦点，可保留已完成本次绘制的后端。"""
    for backend in all_backends():
        if backend is exclude_backend:
            continue
        try:
            if backend.available():
                backend.focus("", {"clear": True})
        except Exception:
            pass


def close_elevated() -> None:
    """幂等关闭所有后端持有的本轮临时 UAC 提权助手，不杀死普通权限主助手。"""
    for backend in all_backends():
        fn = getattr(backend, "close_elevated", None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def shutdown_all() -> None:
    for backend in all_backends():
        try:
            backend.close()
        except Exception:
            pass
