#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Windows 桌面独立执行助手（子进程入口与兼容门面；核心职责已拆入 `loop/desktop_cu/`）。"""
from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import time

if not __package__:
    _this_dir = os.path.normcase(str(Path(__file__).resolve().parent))
    _pkg_parent = str(Path(__file__).resolve().parent.parent)
    sys.path = [_pkg_parent] + [
        p for p in sys.path
        if os.path.normcase(os.path.abspath(p or ".")) not in {_this_dir, os.path.normcase(_pkg_parent)}
    ]

from loop.desktop_cu.win32_core import *
from loop.desktop_cu.win32_core import (
    _BUTTON_STYLES, _CHROMIUM_CLASSES, _COOP, _CURSOR, _EMPTY_CONTAINER_ROLES,
    _EXTERNAL_BROWSER_EXES, _OCR, _ROOT_CONTROL_ROLES, _VISUAL_ONLY_NOTICE,
    _advapi32, _bstr_to_str, _choose_ocr_scale, _clipboard_get_text,
    _clipboard_open_retry, _clipboard_set_text, _com_release, _dedupe_and_prune_controls,
    _dwmapi, _encode_bgra_to_png, _find_chromium_render_hwnd, _find_occluding_window_in_zorder,
    _gdi32, _has_unsaved_hint, _is_chromium_window, _is_external_browser,
    _is_process_elevated, _is_rect_visible_for_hwnd, _kernel32, _native_control,
    _ole32, _oleaut32, _point_belongs_to_hwnd, _process_image_path, _read_back_value,
    _should_use_paste, _user32, _utf16_code_units, _verify_rich_edit,
    _visible_same_pid_popups, _vtbl_call, _wake_chromium_uia, _window_class,
    _window_is_cloaked, _window_rect, _window_state, _window_title, _window_visible_frame,
)
from loop.desktop_cu.overlays import (
    _WIN32_OVERLAY_API_READY, _Win32CoopHud, _Win32FocusOverlay,
    _compute_cursor_hud_rect, _init_win32_overlay_api,
)
from loop.desktop_cu.uia_observe import UiaObserveMixin
from loop.desktop_cu.input_actions import InputActionsMixin
from loop.desktop_cu.ocr_actions import OcrActionsMixin


class DesktopHelperEngine(UiaObserveMixin, InputActionsMixin, OcrActionsMixin):
    """单线程 COM STA 引擎，负责 UIA 遍历、截图、输入执行与焦点引导框。"""

    def __init__(self) -> None:
        if IS_WINDOWS:
            try:
                _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
            except Exception:
                pass
        self._uia_ptr = 0
        self._walker_ptr = 0
        self._snapshots: dict[str, dict] = {}
        self._snap_seq = 0
        self._snap_boot_id = secrets.token_hex(4)
        self._overlay = _Win32FocusOverlay()
        self._hud = _Win32CoopHud()
        self._cursor = _CURSOR.ModotSystemCursor()
        self._ocr = _OCR.WindowsOcrWorker()
        self._coop = _COOP.CooperativeInputController()
        self._bg_wheel_supported_keys: set[tuple[int, str, str]] = set()
        self._self_elevated = bool(_is_process_elevated(None))
        if IS_WINDOWS:
            _ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
            uia = ctypes.c_void_p()
            hr = _ole32.CoCreateInstance(
                ctypes.byref(CLSID_CUIAutomation8), None, 1,
                ctypes.byref(IID_IUIAutomation2), ctypes.byref(uia),
            )
            if hr == 0 and uia.value:
                self._uia_ptr = uia.value
                # IUIAutomation2::put_AutoSetFocus。只影响本助手，不改变用户的 Windows 设置。
                _vtbl_call(self._uia_ptr, 59, ctypes.c_long, [wt.BOOL], False)
                walker = ctypes.c_void_p()
                hr_w = _vtbl_call(self._uia_ptr, 14, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(walker))
                if hr_w == 0 and walker.value:
                    self._walker_ptr = walker.value

    def close(self) -> None:
        try:
            self._ocr.close()
        except Exception:
            pass
        try:
            self._overlay.close()
        except Exception:
            pass
        try:
            self._hud.close()
        except Exception:
            pass
        try:
            self._cursor.close()
        except Exception:
            pass
        _com_release(self._walker_ptr)
        _com_release(self._uia_ptr)
        self._walker_ptr = 0
        self._uia_ptr = 0
        if IS_WINDOWS:
            try:
                _ole32.CoUninitialize()
            except Exception:
                pass

    def dispatch(self, req: dict) -> dict:
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if method == "ping":
            return dict(ok=True, pid=os.getpid(), selfElevated=self._self_elevated, uiaReady=bool(self._uia_ptr))
        if method == "list_windows":
            return self.list_windows(
                query=str(params.get("query") or ""),
                include_minimized=bool(params.get("include_minimized", True)),
            )
        if method == "capture_frame":
            return self.capture_monitor_frame(
                hwnd=int(params["hwnd"]),
                max_width=int(params.get("max_width") or 784),
            )
        if method == "get_window_rect":
            return self.get_window_rect(hwnd=int(params["hwnd"]))
        if method == "observe_window":
            obs_kw: dict = dict(
                hwnd=int(params["hwnd"]),
                capture=str(params.get("capture") or "none"),
                crop_bounds=params.get("crop_bounds"),
                element_id=params.get("element_id"),
                max_nodes=int(params.get("max_nodes") or 160),
                text_offset=int(params.get("text_offset") or 0),
                max_text_chars=int(params.get("max_text_chars") or 6000),
                ocr=str(params.get("ocr") or "auto"),
                zoom_scale=(float(params["zoom_scale"]) if params.get("zoom_scale") is not None else None),
            )
            if params.get("max_long_edge") is not None:
                obs_kw["max_long_edge"] = int(params["max_long_edge"])
            if params.get("image_format") is not None:
                obs_kw["image_format"] = str(params["image_format"])
            if params.get("fresh"):
                obs_kw["fresh"] = True
            return self.observe_window(**obs_kw)
        if method == "act_uia":
            return self.act_uia(
                hwnd=int(params["hwnd"]),
                action=str(params.get("action") or ""),
                snapshot_version=str(params.get("snapshot_version") or ""),
                element_id=str(params.get("element_id") or ""),
                aid=str(params.get("aid") or ""),
                name=str(params.get("name") or ""),
                value=str(params.get("value") or ""),
            )
        if method == "act_input":
            return self.act_input(
                hwnd=int(params["hwnd"]) if params.get("hwnd") is not None else None,
                steps=list(params.get("steps") or []),
                relative_to_window=bool(params.get("relative_to_window", True)),
                check_active_user_input=bool(params.get("check_active_user_input", True)),
                enable_physical_brake=bool(params.get("enable_physical_brake", True)),
                snapshot_version=str(params.get("snapshot_version") or ""),
                anchor_text=str(params.get("anchor_text") or ""),
                region_bounds=params.get("region_bounds"),
                restore_cursor=bool(params.get("restore_cursor", False)),
                restore_focus=bool(params.get("restore_focus", False)),
                cooperative=bool(params.get("cooperative", False)),
                auto_foreground=bool(params.get("auto_foreground", False)),
                check_occlusion=bool(params.get("check_occlusion", False)),
                notice_ms=(int(params["notice_ms"]) if params.get("notice_ms") is not None else None),
                idle_wait_ms=int(params.get("idle_wait_ms") or _COOP.DEFAULT_MOUSE_IDLE_MS),
                typing_idle_ms=int(params.get("typing_idle_ms") or _COOP.DEFAULT_TYPING_IDLE_MS),
                max_wait_ms=int(params.get("max_wait_ms") or _COOP.DEFAULT_MAX_WAIT_MS),
                max_yields=int(params["max_yields"]) if params.get("max_yields") is not None else _COOP.DEFAULT_MAX_YIELDS,
                status_path=str(params.get("status_path") or ""),
            )
        if method == "act_click_text":
            return self.act_click_text(
                hwnd=int(params["hwnd"]),
                text=str(params.get("text") or ""),
                action=str(params.get("action") or "click_text"),
                type_text=str(params.get("type_text") or ""),
                press_enter=bool(params.get("press_enter", False)),
                select_all=bool(params.get("select_all", False)),
                input_method=str(params.get("input_method") or "auto"),
                verify_before_enter=bool(params.get("verify_before_enter", False)),
                menu_item=str(params.get("menu_item") or ""),
                region_bounds=params.get("region_bounds"),
                occurrence=(int(params["occurrence"]) if params.get("occurrence") is not None else None),
                exact=bool(params.get("exact", False)),
                snapshot_version=str(params.get("snapshot_version") or ""),
                restore_cursor=bool(params.get("restore_cursor", True)),
                restore_focus=bool(params.get("restore_focus", False)),
                cooperative=bool(params.get("cooperative", False)),
                auto_foreground=bool(params.get("auto_foreground", False)),
                check_occlusion=bool(params.get("check_occlusion", False)),
                verify_visual_change=bool(params.get("verify_visual_change", False)),
                notice_ms=(int(params["notice_ms"]) if params.get("notice_ms") is not None else None),
                idle_wait_ms=int(params.get("idle_wait_ms") or _COOP.DEFAULT_MOUSE_IDLE_MS),
                typing_idle_ms=int(params.get("typing_idle_ms") or _COOP.DEFAULT_TYPING_IDLE_MS),
                max_wait_ms=int(params.get("max_wait_ms") or _COOP.DEFAULT_MAX_WAIT_MS),
                max_yields=int(params["max_yields"]) if params.get("max_yields") is not None else _COOP.DEFAULT_MAX_YIELDS,
                status_path=str(params.get("status_path") or ""),
                check_active_user_input=bool(params.get("check_active_user_input", True)),
                enable_physical_brake=bool(params.get("enable_physical_brake", True)),
            )
        if method == "act_scroll_read":
            return self.act_scroll_read(
                hwnd=int(params["hwnd"]),
                direction=str(params.get("direction") or "up"),
                pages=int(params.get("pages") or 3),
                stop_text=str(params.get("stop_text") or ""),
                stop_regex=str(params.get("stop_regex") or ""),
                region_bounds=params.get("region_bounds"),
                element_id=str(params.get("element_id") or ""),
                snapshot_version=str(params.get("snapshot_version") or ""),
                wheel_delta=(int(params["wheel_delta"]) if params.get("wheel_delta") is not None else None),
                settle_ms=int(params.get("settle_ms") or 260),
                restore_cursor=bool(params.get("restore_cursor", True)),
                restore_focus=bool(params.get("restore_focus", False)),
                cooperative=bool(params.get("cooperative", False)),
                auto_foreground=bool(params.get("auto_foreground", False)),
                check_occlusion=bool(params.get("check_occlusion", True)),
                try_background_wheel=bool(params.get("try_background_wheel", False)),
                try_keyboard_fallback=bool(params.get("try_keyboard_fallback", True)),
                notice_ms=(int(params["notice_ms"]) if params.get("notice_ms") is not None else None),
                idle_wait_ms=int(params.get("idle_wait_ms") or _COOP.DEFAULT_MOUSE_IDLE_MS),
                typing_idle_ms=int(params.get("typing_idle_ms") or _COOP.DEFAULT_TYPING_IDLE_MS),
                max_wait_ms=int(params.get("max_wait_ms") or _COOP.DEFAULT_MAX_WAIT_MS),
                max_yields=int(params["max_yields"]) if params.get("max_yields") is not None else _COOP.DEFAULT_MAX_YIELDS,
                status_path=str(params.get("status_path") or ""),
                check_active_user_input=bool(params.get("check_active_user_input", True)),
                enable_physical_brake=bool(params.get("enable_physical_brake", True)),
            )
        if method == "manage_window":
            return self.manage_window(
                hwnd=int(params.get("hwnd") or 0),
                action=str(params.get("action") or ""),
                x=(int(params["x"]) if params.get("x") is not None else None),
                y=(int(params["y"]) if params.get("y") is not None else None),
                width=(int(params["width"]) if params.get("width") is not None else None),
                height=(int(params["height"]) if params.get("height") is not None else None),
            )
        if method == "restore_window":
            hwnd_r = int(params.get("hwnd") or 0)
            return self.manage_window(hwnd=hwnd_r, action="restore")
        if method == "set_focus_overlay":
            return self._overlay.set_focus(
                hwnd=int(params.get("hwnd") or 0),
                stage=str(params.get("stage") or "observing"),
                label=str(params.get("label") or ""),
                element_bounds=params.get("elementBounds") or params.get("bounds"),
                pointer_xy=params.get("pointerXY"),
                relative_to_window=bool(params.get("relativeToWindow", False)),
                locale=str(params.get("locale") or ""),
                ttl_sec=float(params.get("ttlSec") or 12.0),
            )
        if method == "clear_focus_overlay":
            if getattr(self, "_hud", None) is not None:
                self._hud.clear_background()
            if getattr(self, "_cursor", None) is not None:
                self._cursor.end_session()
            return self._overlay.clear()
        if method == "get_focus_overlay_state":
            return self._overlay.state()
        return dict(ok=False, errorCode="unknown_method", error=f"未知助手指令：{method}")


def _run_stdio() -> int:
    # 强制 UTF-8 stdio + ensure_ascii=True 纯 ASCII JSON-RPC 线缆编码，彻底杜绝 Windows GBK/CP936 下中文窗口标题触发 UnicodeDecodeError
    for _stream in (sys.stdin, sys.stdout):
        if hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    engine = DesktopHelperEngine()
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                if req.get("method") == "shutdown":
                    sys.stdout.write(json.dumps({"id": req.get("id"), "result": {"ok": True}}, ensure_ascii=True) + "\n")
                    sys.stdout.flush()
                    break
                res = engine.dispatch(req)
                sys.stdout.write(json.dumps({"id": req.get("id"), "result": res}, ensure_ascii=True) + "\n")
                sys.stdout.flush()
            except Exception as exc:
                sys.stdout.write(json.dumps({"id": None, "result": {"ok": False, "errorCode": "helper_exception", "error": str(exc)}}, ensure_ascii=True) + "\n")
                sys.stdout.flush()
    finally:
        engine.close()
    return 0


def _run_loopback_server(port_file: str, token: str, owner_file: str = "") -> int:
    """An abandoned UAC launch must terminate even if shutdown RPC was never possible."""
    if not owner_file:
        return _serve_loopback(port_file, token, lambda: True)
    owner = Path(owner_file)
    try:
        pid = int(owner.read_text(encoding="ascii"))
    except FileNotFoundError:
        return 0
    handle = _kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        return 0
    try:
        def active():
            return owner.is_file() and _kernel32.WaitForSingleObject(wt.HANDLE(handle), 0) == 0x102  # WAIT_TIMEOUT
        return _serve_loopback(port_file, token, active) if active() else 0
    finally:
        _kernel32.CloseHandle(handle)


def _serve_loopback(port_file: str, token: str, active) -> int:
    """按需 UAC 提权模式：仅监听 127.0.0.1 临时端口，校验随轮随机 Token，收到 shutdown 即退出。"""
    engine = DesktopHelperEngine()
    lock = threading.Lock()
    stop_event = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_POST(self):
            if self.headers.get("X-Modot-Helper-Token") != token:
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 8 * 1024 * 1024))
            try:
                req = json.loads(body.decode("utf-8"))
                if req.get("method") == "shutdown":
                    payload = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(payload)
                    stop_event.set()
                    return
                with lock:
                    res = engine.dispatch(req)
                payload = json.dumps(res, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(payload)
            except Exception as exc:
                payload = json.dumps({"ok": False, "errorCode": "helper_exception", "error": str(exc)}, ensure_ascii=False).encode("utf-8")
                self.send_response(500)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.end_headers()
                self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    meta_path = Path(port_file)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = meta_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": port, "pid": os.getpid(), "elevated": engine._self_elevated}), encoding="utf-8")
    os.replace(tmp, meta_path)

    def _serve():
        server.serve_forever(poll_interval=0.1)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()
    try:
        while not stop_event.is_set() and active():
            stop_event.wait(0.2)
    finally:
        server.shutdown()
        server.server_close()
        engine.close()
        try:
            meta_path.unlink()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modot Windows Desktop Execution Helper")
    parser.add_argument("--stdio", action="store_true", help="stdio JSON-RPC mode")
    parser.add_argument("--loopback-server", action="store_true", help="authenticated 127.0.0.1 mode for UAC elevated helper")
    parser.add_argument("--port-file", default="", help="metadata file path written once loopback server binds")
    parser.add_argument("--owner-file", default="")
    parser.add_argument("--token", default="", help="per-run shared secret token")
    args = parser.parse_args(argv)
    if args.loopback_server:
        if not args.port_file or not args.token:
            sys.stderr.write("loopback-server requires --port-file and --token\n")
            return 2
        return _run_loopback_server(args.port_file, args.token, args.owner_file)
    return _run_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
