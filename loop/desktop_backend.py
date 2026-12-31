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

from .platform.mac_desktop_backend import (
    _ElectronMacBridge,
    _MacHelperSession,
    MacHostDesktopBackend as _MacHostDesktopBackendImpl,
)


class MacHostDesktopBackend(_MacHostDesktopBackendImpl, DesktopBackend):
    """macOS 外置应用窗口后端（继承 DesktopBackend 统一接口并委托 loop.platform.mac_desktop_backend）。"""


# ─────────────────────────── 3. 全局可插拔后端注册表 ───────────────────────────

_BACKENDS_LOCK = threading.RLock()
_BUILTIN_BROWSER = BuiltinBrowserCdpBackend()
_HOST_DESKTOP = HostDesktopBackend()
_MAC_HOST_DESKTOP = MacHostDesktopBackend()
_ISOLATED_DESKTOP: DesktopBackend | None = None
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


def isolated_backend():
    """返回全局注册的隔离桌面执行后端单例（惰性无子进程开销，atexit 自动清理）。"""
    global _ISOLATED_DESKTOP
    inst = _ISOLATED_DESKTOP
    if inst is not None:
        return inst
    from .desktop_cu.isolated_backend import IsolatedSessionBackend
    with _BACKENDS_LOCK:
        if _ISOLATED_DESKTOP is None:
            _ISOLATED_DESKTOP = IsolatedSessionBackend()
            _EXTRA_BACKENDS.setdefault("isolated_desktop", _ISOLATED_DESKTOP)
            atexit.register(_ISOLATED_DESKTOP.close)
        return _ISOLATED_DESKTOP


def isolated_desktop_backend():
    """`isolated_backend()` 的显式语义别名。"""
    return isolated_backend()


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
        iso = _EXTRA_BACKENDS.get("isolated_desktop")
        custom_extras = [b for k, b in _EXTRA_BACKENDS.items() if k != "isolated_desktop"]
    tail = ([iso] if iso is not None else []) + [_HOST_DESKTOP, _MAC_HOST_DESKTOP]
    return [_BUILTIN_BROWSER, *custom_extras, *tail]


if "loop.desktop_cu.isolated_backend" not in sys.modules:
    register_backend("isolated_desktop", isolated_backend())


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
