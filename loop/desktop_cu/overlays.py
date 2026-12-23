#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""无侵入透明置顶引导标注框（_Win32FocusOverlay）与人机协作 HUD（_Win32CoopHud）。"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
import time

from .win32_core import *
from .win32_core import (
    _MONITORINFO, _PAINTSTRUCT, _WNDCLASSW, _gdi32, _is_rect_visible_for_hwnd,
    _kernel32, _user32, _window_rect, _window_title,
)

_WIN32_OVERLAY_API_READY = False


def _init_win32_overlay_api() -> None:
    global _WIN32_OVERLAY_API_READY
    if _WIN32_OVERLAY_API_READY or not IS_WINDOWS:
        return
    _WIN32_OVERLAY_API_READY = True
    _user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterClassW.argtypes = [ctypes.c_void_p]
    _user32.CreateWindowExW.argtypes = [
        wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wt.HWND
    _user32.SetLayeredWindowAttributes.argtypes = [wt.HWND, wt.COLORREF, ctypes.c_ubyte, wt.DWORD]
    _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _user32.InvalidateRect.argtypes = [wt.HWND, ctypes.c_void_p, wt.BOOL]
    _user32.UpdateWindow.argtypes = [wt.HWND]
    _user32.UpdateWindow.restype = wt.BOOL
    _user32.MonitorFromPoint.argtypes = [wt.POINT, wt.DWORD]
    _user32.MonitorFromPoint.restype = wt.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wt.BOOL
    if hasattr(_user32, "GetDpiForWindow"):
        _user32.GetDpiForWindow.argtypes = [wt.HWND]
        _user32.GetDpiForWindow.restype = wt.UINT
    _user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.BeginPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.BeginPaint.restype = wt.HDC
    _user32.EndPaint.argtypes = [wt.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.FillRect.argtypes = [wt.HDC, ctypes.POINTER(wt.RECT), wt.HBRUSH]
    _user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(wt.RECT), wt.UINT]
    _user32.SetTimer.argtypes = [wt.HWND, ctypes.c_size_t, wt.UINT, ctypes.c_void_p]
    _user32.KillTimer.argtypes = [wt.HWND, ctypes.c_size_t]
    _user32.DestroyWindow.argtypes = [wt.HWND]
    _gdi32.CreateSolidBrush.argtypes = [wt.COLORREF]
    _gdi32.CreateSolidBrush.restype = wt.HBRUSH
    _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wt.COLORREF]
    _gdi32.CreatePen.restype = wt.HPEN
    _gdi32.GetStockObject.argtypes = [ctypes.c_int]
    _gdi32.GetStockObject.restype = wt.HGDIOBJ
    _gdi32.Rectangle.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _gdi32.RoundRect.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _gdi32.Ellipse.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _gdi32.Polygon.argtypes = [wt.HDC, ctypes.POINTER(wt.POINT), ctypes.c_int]
    _gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
    _gdi32.SetTextColor.argtypes = [wt.HDC, wt.COLORREF]
    _gdi32.CreateFontW.argtypes = [
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR,
    ]
    _gdi32.CreateFontW.restype = wt.HFONT
    _kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wt.HMODULE


class _Win32FocusOverlay:
    """外部 Windows 窗口上的原生透明点击穿透模拟焦点层。

    安全与零干扰保证：
    - WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST：绝不抢焦点、不吃点击、不进 Alt-Tab；
    - WDA_EXCLUDEFROMCAPTURE：被 Windows DWM 从截屏与 PrintWindow 中排除，绝不污染模型画面；
    - 120ms 实时核对 IsIconic + WindowFromPoint 遮挡与窗口移动：目标被其他前台应用挡住或最小化立即 SW_HIDE，绝不把指针画到前台应用上；
    - 12 秒无刷新自动 TTL 清除，进程退出/停机/用户接管立即销毁。
    """

    COLORKEY = 0x00FF00FF  # RGB(255, 0, 255) 透明键色
    MSG_UPDATE = 0x8001
    TIMER_ID = 1

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict | None = None
        self._hwnd = 0
        self._tid = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._visible = False
        self._visibility = "cleared"

    def _ensure_started(self) -> bool:
        if not IS_WINDOWS:
            return False
        if self._thread and self._thread.is_alive() and self._hwnd:
            return True
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=1.5)
        return bool(self._hwnd)

    def _run_loop(self) -> None:
        _init_win32_overlay_api()
        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        def _sync_window(ohwnd: int) -> None:
            with self._lock:
                st = dict(self._state) if self._state else None
            if not st or time.monotonic() > st.get("expiresAt", 0):
                with self._lock:
                    self._state = None
                    self._visible = False
                    self._visibility = "cleared"
                _user32.ShowWindow(ohwnd, 0)  # SW_HIDE
                return
            thwnd = int(st.get("hwnd") or 0)
            if not thwnd or not _user32.IsWindow(thwnd):
                with self._lock:
                    self._state = None
                    self._visible = False
                    self._visibility = "cleared"
                _user32.ShowWindow(ohwnd, 0)
                return
            if _user32.IsIconic(thwnd):
                with self._lock:
                    self._visible = False
                    self._visibility = "minimized"
                _user32.ShowWindow(ohwnd, 0)
                return
            wx, wy, ww, wh = _window_rect(thwnd)
            if ww <= 4 or wh <= 4:
                with self._lock:
                    self._visible = False
                    self._visibility = "occluded"
                _user32.ShowWindow(ohwnd, 0)
                return
            rel_box = st.get("relBox")
            rel_pt = st.get("relPt")
            if rel_box:
                check_rect = (wx + rel_box[0], wy + rel_box[1], max(6, rel_box[2]), max(6, rel_box[3]))
            else:
                check_rect = (wx, wy, ww, wh)
            abs_pt = (wx + rel_pt[0], wy + rel_pt[1]) if rel_pt else None
            if not _is_rect_visible_for_hwnd(thwnd, check_rect, pointer_pt=abs_pt):
                with self._lock:
                    self._visible = False
                    self._visibility = "occluded"
                _user32.ShowWindow(ohwnd, 0)
                return
            with self._lock:
                self._visible = True
                self._visibility = "visible"
            # HWND_TOPMOST = -1, SWP_NOACTIVATE(0x0010) | SWP_SHOWWINDOW(0x0040)
            _user32.SetWindowPos(ohwnd, wt.HWND(-1), wx, wy, ww, wh, 0x0010 | 0x0040)
            _user32.InvalidateRect(ohwnd, None, True)

        def _paint(ohwnd: int) -> None:
            ps = _PAINTSTRUCT()
            hdc = _user32.BeginPaint(ohwnd, ctypes.byref(ps))
            if not hdc:
                return
            try:
                rc = wt.RECT()
                _user32.GetClientRect(ohwnd, ctypes.byref(rc))
                cw, ch = max(1, rc.right - rc.left), max(1, rc.bottom - rc.top)
                bg = _gdi32.CreateSolidBrush(self.COLORKEY)
                _user32.FillRect(hdc, ctypes.byref(rc), bg)
                _gdi32.DeleteObject(bg)

                with self._lock:
                    st = dict(self._state) if self._state else None
                if not st:
                    return
                stage = str(st.get("stage") or "observing")
                if stage == "executed":
                    stage = "acted"
                is_en = str(st.get("locale") or os.environ.get("MODOT_UI_LOCALE") or "").lower().startswith("en")
                # Windows COLORREF 是 0x00BBGGRR：#FF7A1A -> 0x001A7AFF, #14A37F -> 0x007FA314, #FFB020 -> 0x0020B0FF
                if stage in {"verified", "yielding"}:
                    accent = 0x007FA314
                elif stage == "notice":
                    accent = 0x0020B0FF
                else:
                    accent = 0x001A7AFF
                if is_en:
                    stage_txt = {
                        "preparing": "Preparing",
                        "notice": "Borrowing input",
                        "yielding": "Yielded to you",
                        "borrowing": "Flash-borrowing",
                        "acted": "Executed",
                        "verified": "Verified",
                    }.get(stage, "Inspecting")
                else:
                    stage_txt = {
                        "preparing": "准备操作",
                        "notice": "即将借用键鼠",
                        "yielding": "已让出键鼠",
                        "borrowing": "闪借操作中",
                        "acted": "已执行",
                        "verified": "已确认结果",
                    }.get(stage, "正在查看")
                lbl = str(st.get("label") or "").strip()
                badge = f"Modot · {stage_txt}" + (f" · {lbl[:36]}" if lbl else "")

                pen = _gdi32.CreatePen(0, 3, accent)
                null_brush = _gdi32.GetStockObject(5)  # NULL_BRUSH
                old_pen = _gdi32.SelectObject(hdc, pen)
                old_br = _gdi32.SelectObject(hdc, null_brush)

                rel_box = st.get("relBox")
                rel_pt = st.get("relPt")

                if not rel_box and not rel_pt:
                    _gdi32.Rectangle(hdc, 2, 2, cw - 2, ch - 2)
                else:
                    if rel_box:
                        bx = max(1, min(cw - 4, int(rel_box[0])))
                        by = max(1, min(ch - 4, int(rel_box[1])))
                        bw = max(6, min(cw - bx - 1, int(rel_box[2])))
                        bh = max(6, min(ch - by - 1, int(rel_box[3])))
                        _gdi32.RoundRect(hdc, bx, by, bx + bw, by + bh, 8, 8)
                    if rel_pt:
                        px = max(4, min(cw - 24, int(rel_pt[0])))
                        py = max(4, min(ch - 24, int(rel_pt[1])))
                        if stage == "acted":
                            _gdi32.Ellipse(hdc, px - 12, py - 12, px + 12, py + 12)
                        # 自定义 Modot 指针（白边黑芯 + 橙色同心圆标）
                        pts = (wt.POINT * 4)(
                            wt.POINT(px, py),
                            wt.POINT(px + 16, py + 9),
                            wt.POINT(px + 9, py + 11),
                            wt.POINT(px + 6, py + 18),
                        )
                        w_pen = _gdi32.CreatePen(0, 2, 0x00FFFFFF)
                        d_br = _gdi32.CreateSolidBrush(0x00221A1C)
                        _gdi32.SelectObject(hdc, w_pen)
                        _gdi32.SelectObject(hdc, d_br)
                        _gdi32.Polygon(hdc, pts, 4)
                        a_br = _gdi32.CreateSolidBrush(accent)
                        _gdi32.SelectObject(hdc, a_br)
                        _gdi32.Ellipse(hdc, px + 11, py + 11, px + 21, py + 21)
                        w_br = _gdi32.CreateSolidBrush(0x00FFFFFF)
                        _gdi32.SelectObject(hdc, w_br)
                        _gdi32.Ellipse(hdc, px + 14, py + 14, px + 18, py + 18)
                        _gdi32.SelectObject(hdc, pen)
                        _gdi32.SelectObject(hdc, null_brush)
                        for obj in (w_pen, d_br, a_br, w_br):
                            _gdi32.DeleteObject(obj)

                # 阶段状态胶囊标签（右上角或指针旁）
                pill_w = min(cw - 16, max(120, len(badge) * 12 + 28))
                pill_h = 26
                if rel_pt:
                    tx = max(8, min(cw - pill_w - 8, int(rel_pt[0]) + 22))
                    ty = max(8, min(ch - pill_h - 8, int(rel_pt[1]) + 14))
                else:
                    tx = max(8, cw - pill_w - 14)
                    ty = 12
                pill_br = _gdi32.CreateSolidBrush(0x00221A1C)
                pill_pen = _gdi32.CreatePen(0, 1, accent)
                _gdi32.SelectObject(hdc, pill_pen)
                _gdi32.SelectObject(hdc, pill_br)
                _gdi32.RoundRect(hdc, tx, ty, tx + pill_w, ty + pill_h, 12, 12)
                font = _gdi32.CreateFontW(-13, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
                old_font = _gdi32.SelectObject(hdc, font)
                _gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
                _gdi32.SetTextColor(hdc, 0x00FFFFFF)
                trc = wt.RECT(tx + 8, ty + 3, tx + pill_w - 6, ty + pill_h - 2)
                _user32.DrawTextW(hdc, badge, -1, ctypes.byref(trc), 0x00000024 | 0x00008000)
                _gdi32.SelectObject(hdc, old_font)
                _gdi32.SelectObject(hdc, old_pen)
                _gdi32.SelectObject(hdc, old_br)
                for obj in (font, pill_br, pill_pen, pen):
                    _gdi32.DeleteObject(obj)
            finally:
                _user32.EndPaint(ohwnd, ctypes.byref(ps))

        def wndproc(ohwnd, msg, wp, lp):
            if msg == 0x0084:  # WM_NCHITTEST -> HTTRANSPARENT
                return -1
            if msg == 0x0021:  # WM_MOUSEACTIVATE -> MA_NOACTIVATE
                return 3
            if msg == 0x000F:  # WM_PAINT
                _paint(ohwnd)
                return 0
            if msg == 0x0113 or msg == self.MSG_UPDATE:  # WM_TIMER / MSG_UPDATE
                _sync_window(ohwnd)
                return 0
            if msg == 0x0002:  # WM_DESTROY
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(ohwnd, msg, wp, lp)

        cb = WNDPROC(wndproc)
        hinst = _kernel32.GetModuleHandleW(None)
        cls = f"ModotSimFocusOverlay_{os.getpid()}"
        wc = _WNDCLASSW(0, ctypes.cast(cb, ctypes.c_void_p), 0, 0, hinst, None, None, None, None, cls)
        _user32.RegisterClassW(ctypes.byref(wc))
        ex_style = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        ohwnd = _user32.CreateWindowExW(ex_style, cls, "", 0x80000000, 0, 0, 1, 1, None, None, hinst, None)
        if not ohwnd:
            self._ready.set()
            return
        _user32.SetLayeredWindowAttributes(ohwnd, self.COLORKEY, 255, LWA_COLORKEY)
        try:
            _user32.SetWindowDisplayAffinity(ohwnd, WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
        _user32.SetTimer(ohwnd, self.TIMER_ID, 120, None)
        self._hwnd = int(ohwnd)
        self._tid = int(_kernel32.GetCurrentThreadId())
        self._ready.set()
        msg = wt.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
        self._hwnd = 0

    def set_focus(self, *, hwnd: int, stage: str = "observing", label: str = "",
                  element_bounds: list[int] | None = None, pointer_xy: list[int] | None = None,
                  relative_to_window: bool = False, locale: str = "",
                  ttl_sec: float = 12.0) -> dict:
        if not IS_WINDOWS or not hwnd or not _user32.IsWindow(hwnd):
            self.clear()
            return dict(ok=False, overlayVisibility="cleared", errorCode="window_closed")
        if _user32.IsIconic(hwnd):
            self.clear()
            return dict(ok=True, overlayVisibility="minimized", stage=stage)
        stage_norm = "acted" if stage == "executed" else str(stage or "observing")
        wx, wy, ww, wh = _window_rect(hwnd)
        rel_box = None
        if isinstance(element_bounds, (list, tuple)) and len(element_bounds) == 4:
            bx, by, bw, bh = [int(v) for v in element_bounds]
            if bw > 0 and bh > 0:
                if relative_to_window:
                    rel_box = (bx, by, bw, bh)
                else:
                    rel_box = (bx - wx, by - wy, bw, bh)
        rel_pt = None
        if isinstance(pointer_xy, (list, tuple)) and len(pointer_xy) == 2:
            if relative_to_window:
                rel_pt = (int(pointer_xy[0]), int(pointer_xy[1]))
            else:
                rel_pt = (int(pointer_xy[0]) - wx, int(pointer_xy[1]) - wy)
        elif rel_box:
            rel_pt = (rel_box[0] + rel_box[2] // 2, rel_box[1] + rel_box[3] // 2)

        check_rect = (wx + rel_box[0], wy + rel_box[1], max(6, rel_box[2]), max(6, rel_box[3])) if rel_box else (wx, wy, ww, wh)
        abs_pt = (wx + rel_pt[0], wy + rel_pt[1]) if rel_pt else None
        visible_now = _is_rect_visible_for_hwnd(hwnd, check_rect, pointer_pt=abs_pt)
        with self._lock:
            self._state = dict(
                hwnd=hwnd,
                stage=stage_norm,
                label=str(label or "")[:80],
                locale=str(locale or os.environ.get("MODOT_UI_LOCALE") or ""),
                relBox=rel_box,
                relPt=rel_pt,
                expiresAt=time.monotonic() + max(2.0, min(ttl_sec, 30.0)),
            )
            self._visibility = "visible" if visible_now else "occluded"
        if self._ensure_started():
            _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
        return dict(
            ok=True,
            overlayVisibility="visible" if visible_now else "occluded",
            stage=stage_norm,
            windowBounds=dict(x=wx, y=wy, w=ww, h=wh),
            elementBounds=[wx + rel_box[0], wy + rel_box[1], rel_box[2], rel_box[3]] if rel_box else None,
            pointerXY=[wx + rel_pt[0], wy + rel_pt[1]] if rel_pt else None,
        )

    def state(self) -> dict:
        with self._lock:
            st = dict(self._state) if self._state else None
            vis = self._visibility
            flag = self._visible
        ohwnd = int(self._hwnd or 0)
        win_vis = bool(IS_WINDOWS and ohwnd and _user32.IsWindow(ohwnd) and _user32.IsWindowVisible(ohwnd))
        return dict(
            ok=True,
            overlayHwnd=ohwnd,
            overlayVisibility=vis,
            visibleFlag=flag,
            isWindowVisible=win_vis,
            stage=(st or {}).get("stage") or "cleared",
        )

    def clear(self) -> dict:
        with self._lock:
            self._state = None
            self._visible = False
            self._visibility = "cleared"
        if self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
            except Exception:
                pass
        return dict(ok=True, cleared=True, overlayVisibility="cleared")

    def close(self) -> None:
        self.clear()
        if self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        if self._tid:
            try:
                _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.6)
        self._hwnd = 0
        self._tid = 0


def _compute_cursor_hud_rect(
    cursor_xy: tuple[int, int] | None,
    width: int,
    height: int,
    work_rect: tuple[int, int, int, int],
    *,
    scale: float = 1.0,
) -> tuple[int, int, int, int]:
    """计算贴在真实鼠标光标正下方的状态胶囊矩形（DPI 自适应；靠近底边或任务栏自动翻到光标正上方）。"""
    wl, wt_, wr, wb = work_rect
    ww = max(1, int(wr) - int(wl))
    wh = max(1, int(wb) - int(wt_))
    s = max(1.0, float(scale or 1.0))
    margin = max(8, int(round(8 * s)))
    w = max(1, min(int(width), max(1, ww - margin * 2)))
    h = max(1, min(int(height), max(1, wh - margin * 2)))
    if cursor_xy is None:
        x = int(wl) + max(margin, (ww - w) // 2)
        y = int(wt_) + max(margin, int(round(18 * s)))
        return (x, y, w, h)
    px, py = int(cursor_xy[0]), int(cursor_xy[1])
    # 水平居中、紧贴真实光标箭头正下方（预留 ~32dp 避开标准箭头本体，既不压光标又在视线正中）
    below_gap = int(round(32 * s))
    above_gap = int(round(14 * s))
    x = px - (w // 2)
    y = py + below_gap
    if y + h > int(wb) - margin:
        y_above = py - h - above_gap
        if y_above >= int(wt_) + margin:
            y = y_above
        else:
            y = int(wb) - h - margin
    x = max(int(wl) + margin, min(int(wr) - w - margin, x))
    y = max(int(wt_) + margin, min(int(wb) - h - margin, y))
    return (x, y, w, h)


class _Win32CoopHud:
    """附在真实鼠标光标正下方的原生透明穿透实时状态小胶囊（DPI 自适应、60 FPS 贴身跟随、0 抢焦点、0 挡点击、不进截图与 OCR）。

    统一解决两个关键体验问题：
        1. 用户视觉焦点天然在真实光标上，所有状态（后台查看/切前台倒计时/正在使用键鼠/已还给你/已用完归还）
           统一贴在真实光标正下方，不再把提示丢在目标窗口角落里；
        2. 感知各显示器真实缩放比例与任务栏工作区（rcWork），高分屏字清晰不裁切、触底自动翻到光标正上方。
    """

    COLORKEY = 0x00FF00FF  # RGB(255, 0, 255)
    MSG_UPDATE = 0x0400 + 82
    TIMER_ID = 2
    _HIGH_PRIORITY_STAGES = frozenset({"notice", "borrowing", "yielding", "released"})

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hwnd = 0
        self._tid = 0

    @staticmethod
    def _disabled() -> bool:
        return (
            (not IS_WINDOWS)
            or os.environ.get("HARNESS_START_HIDDEN") == "1"
            or os.environ.get("MODOT_DISABLE_DESKTOP_OVERLAY") == "1"
        )

    def _ensure_started(self) -> bool:
        if self._disabled():
            return False
        if self._hwnd and _user32.IsWindow(self._hwnd):
            return True
        if self._thread is None or not self._thread.is_alive():
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_loop, name="modot-coop-hud", daemon=True)
            self._thread.start()
            self._ready.wait(1.5)
        return bool(self._hwnd and _user32.IsWindow(self._hwnd))

    @staticmethod
    def _query_dpi_scale(ohwnd: int) -> float:
        try:
            if ohwnd and hasattr(_user32, "GetDpiForWindow"):
                dpi = int(_user32.GetDpiForWindow(ohwnd) or 0)
                if 72 <= dpi <= 480:
                    return max(1.0, dpi / 96.0)
        except Exception:
            pass
        return 1.0

    @staticmethod
    def _work_area_for_point(px: int | None, py: int | None) -> tuple[int, int, int, int]:
        if px is not None and py is not None:
            try:
                hmon = _user32.MonitorFromPoint(wt.POINT(int(px), int(py)), 2)  # MONITOR_DEFAULTTONEAREST
                if hmon:
                    mi = _MONITORINFO()
                    mi.cbSize = ctypes.sizeof(_MONITORINFO)
                    if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                        rc = mi.rcWork
                        if (rc.right - rc.left) >= 200 and (rc.bottom - rc.top) >= 200:
                            return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
            except Exception:
                pass
        vx = int(_user32.GetSystemMetrics(76) or 0)  # SM_XVIRTUALSCREEN
        vy = int(_user32.GetSystemMetrics(77) or 0)  # SM_YVIRTUALSCREEN
        vw = max(800, int(_user32.GetSystemMetrics(78) or _user32.GetSystemMetrics(0) or 1280))
        vh = max(600, int(_user32.GetSystemMetrics(79) or _user32.GetSystemMetrics(1) or 720))
        return (vx, vy, vx + vw, vy + vh)

    @staticmethod
    def _measure_text_width(label: str, font_px: int, scale: float) -> int:
        if not label:
            return 0
        try:
            hdc = _user32.GetDC(0)
            if hdc:
                font = _gdi32.CreateFontW(font_px, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
                old = _gdi32.SelectObject(hdc, font) if font else None
                try:
                    rc = wt.RECT(0, 0, 0, 0)
                    # DT_CALCRECT(0x0400) | DT_SINGLELINE(0x0020) | DT_NOPREFIX(0x0800)
                    _user32.DrawTextW(hdc, label, -1, ctypes.byref(rc), 0x0400 | 0x0020 | 0x0800)
                    if rc.right > 0:
                        return int(rc.right)
                finally:
                    if old:
                        _gdi32.SelectObject(hdc, old)
                    if font:
                        _gdi32.DeleteObject(font)
                    _user32.ReleaseDC(0, hdc)
        except Exception:
            pass
        return int(round(sum((14 if ord(ch) > 127 else 8) for ch in label) * scale))

    def _run_loop(self) -> None:
        _init_win32_overlay_api()
        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
        last_paint_sig = [""]
        last_pos = [None]  # (x, y, w, h)
        last_z_tick = [0.0]
        text_width_cache = [("", 0, 0)]  # (label, font_px, measured_px)

        def _sync_window(ohwnd: int, force_repaint: bool = False) -> None:
            with self._lock:
                st = dict(self._state) if self._state else None
            if not st or time.monotonic() > float(st.get("expiresAt") or 0):
                with self._lock:
                    self._state = None
                if last_pos[0] is not None:
                    last_pos[0] = None
                    last_paint_sig[0] = ""
                    _user32.ShowWindow(ohwnd, 0)
                return

            scale = self._query_dpi_scale(ohwnd)
            label = str(st.get("label") or "")
            stage = str(st.get("stage") or "notice")
            progress = st.get("progress")
            font_px = -max(11, int(round(11.5 * scale)))
            if text_width_cache[0][0] == label and text_width_cache[0][1] == font_px:
                tw = text_width_cache[0][2]
            else:
                tw = self._measure_text_width(label, font_px, scale)
                text_width_cache[0] = (label, font_px, tw)

            pad_l = int(round(10 * scale))
            dot_d = max(6, int(round(7 * scale)))
            dot_gap = int(round(7 * scale))
            pad_r = int(round(11 * scale))
            raw_w = pad_l + dot_d + dot_gap + tw + pad_r
            w = max(int(round(108 * scale)), min(int(round(360 * scale)), raw_w))
            h = int(round((29 if stage == "notice" else 26) * scale))

            # 读取实时物理鼠标坐标，水平居中贴在真实光标正下方；触底或靠近任务栏自动翻到光标正上方
            pt = wt.POINT()
            has_pt = bool(_user32.GetCursorPos(ctypes.byref(pt)))
            cursor_xy = (int(pt.x), int(pt.y)) if has_pt else None
            work_rect = self._work_area_for_point(pt.x if has_pt else None, pt.y if has_pt else None)
            x, y, w, h = _compute_cursor_hud_rect(cursor_xy, w, h, work_rect, scale=scale)

            pos = (x, y, w, h)
            pct_sig = "" if progress is None else str(int(round(float(progress) * 40)))
            paint_sig = f"{stage}|{label}|{pct_sig}|{w}|{h}|{font_px}"
            now_m = time.monotonic()
            need_move = (pos != last_pos[0]) or (now_m - last_z_tick[0] >= 0.22)
            need_paint = force_repaint or (paint_sig != last_paint_sig[0]) or (last_pos[0] is None)
            if need_move or force_repaint:
                last_pos[0] = pos
                last_z_tick[0] = now_m
                # HWND_TOPMOST = -1, SWP_NOACTIVATE(0x0010) | SWP_SHOWWINDOW(0x0040)
                _user32.SetWindowPos(ohwnd, wt.HWND(-1), x, y, w, h, 0x0010 | 0x0040)
            if need_paint:
                last_paint_sig[0] = paint_sig
                _user32.InvalidateRect(ohwnd, None, True)
                _user32.UpdateWindow(ohwnd)

        def _paint(ohwnd: int) -> None:
            ps = _PAINTSTRUCT()
            hdc = _user32.BeginPaint(ohwnd, ctypes.byref(ps))
            if not hdc:
                return
            try:
                rc = wt.RECT()
                _user32.GetClientRect(ohwnd, ctypes.byref(rc))
                cw, ch = max(1, rc.right - rc.left), max(1, rc.bottom - rc.top)
                bg_key = _gdi32.CreateSolidBrush(self.COLORKEY)
                _user32.FillRect(hdc, ctypes.byref(rc), bg_key)
                _gdi32.DeleteObject(bg_key)

                with self._lock:
                    st = dict(self._state) if self._state else None
                if not st:
                    return
                scale = self._query_dpi_scale(ohwnd)
                stage = str(st.get("stage") or "notice")
                label = str(st.get("label") or "").strip()
                progress = st.get("progress")
                # Windows COLORREF 0x00BBGGRR:
                # Amber #FFB020 -> 0x0020B0FF | Orange #FF7A1A -> 0x001A7AFF
                # Emerald #18B88C -> 0x008CB818 | Slate-Blue #6B9EFF -> 0x00FF9E6B
                if stage == "notice":
                    accent = 0x0020B0FF
                    dot_color = 0x0020B0FF
                elif stage == "borrowing":
                    accent = 0x001A7AFF
                    dot_color = 0x001A7AFF
                elif stage == "background":
                    accent = 0x00FF9E6B
                    dot_color = 0x00FF9E6B
                else:
                    accent = 0x008CB818
                    dot_color = 0x008CB818

                border_w = max(1, int(round(1.5 * scale)))
                inset = border_w
                corner = int(round(13 * scale))
                pill_br = _gdi32.CreateSolidBrush(0x0018191A)
                pill_pen = _gdi32.CreatePen(0, border_w, accent)
                old_br = _gdi32.SelectObject(hdc, pill_br)
                old_pen = _gdi32.SelectObject(hdc, pill_pen)
                _gdi32.RoundRect(hdc, inset, inset, cw - inset, ch - inset, corner, corner)

                bar_h = max(2, int(round(2.5 * scale))) if stage == "notice" else 0
                bar_gap = int(round(2 * scale)) if stage == "notice" else 0
                content_bottom = ch - inset - (bar_h + bar_gap if stage == "notice" else 0)

                # 状态圆点
                pad_l = int(round(10 * scale))
                dot_d = max(6, int(round(7 * scale)))
                dot_r = dot_d // 2
                dot_cx = pad_l + dot_r
                cy = (inset + content_bottom) // 2
                dot_br = _gdi32.CreateSolidBrush(dot_color)
                dot_pen = _gdi32.CreatePen(0, 1, dot_color)
                _gdi32.SelectObject(hdc, dot_br)
                _gdi32.SelectObject(hdc, dot_pen)
                _gdi32.Ellipse(hdc, dot_cx - dot_r, cy - dot_r, dot_cx + dot_r, cy + dot_r)

                # 预告阶段底部倒计时进度条
                bar_br = None
                if stage == "notice" and isinstance(progress, (int, float)):
                    ratio = max(0.0, min(1.0, float(progress)))
                    bar_inset = pad_l
                    bar_total = max(1, cw - bar_inset * 2)
                    bar_w = int(round(bar_total * ratio))
                    if bar_w > 0:
                        bar_br = _gdi32.CreateSolidBrush(accent)
                        bar_y1 = ch - inset - bar_gap
                        bar_y0 = max(inset + 2, bar_y1 - bar_h)
                        brc = wt.RECT(bar_inset, bar_y0, bar_inset + bar_w, bar_y1)
                        _user32.FillRect(hdc, ctypes.byref(brc), bar_br)

                font_px = -max(11, int(round(11.5 * scale)))
                font = _gdi32.CreateFontW(font_px, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI")
                old_font = _gdi32.SelectObject(hdc, font)
                _gdi32.SetBkMode(hdc, 1)
                _gdi32.SetTextColor(hdc, 0x00F5F8FA)
                text_x = pad_l + dot_d + int(round(7 * scale))
                pad_r = int(round(11 * scale))
                trc = wt.RECT(text_x, inset, cw - pad_r, content_bottom)
                # DT_SINGLELINE(0x20) | DT_VCENTER(0x04) | DT_END_ELLIPSIS(0x8000) | DT_NOPREFIX(0x0800)
                _user32.DrawTextW(hdc, label, -1, ctypes.byref(trc), 0x00000024 | 0x00008000 | 0x00000800)

                _gdi32.SelectObject(hdc, old_font)
                _gdi32.SelectObject(hdc, old_pen)
                _gdi32.SelectObject(hdc, old_br)
                for obj in (font, dot_br, dot_pen, pill_br, pill_pen, bar_br):
                    if obj:
                        _gdi32.DeleteObject(obj)
            finally:
                _user32.EndPaint(ohwnd, ctypes.byref(ps))

        def wndproc(ohwnd, msg, wp, lp):
            if msg == 0x0084:  # WM_NCHITTEST -> HTTRANSPARENT
                return -1
            if msg == 0x0021:  # WM_MOUSEACTIVATE -> MA_NOACTIVATE
                return 3
            if msg == 0x000F:  # WM_PAINT
                _paint(ohwnd)
                return 0
            if msg == self.MSG_UPDATE:
                _sync_window(ohwnd, force_repaint=True)
                return 0
            if msg == 0x0113:  # WM_TIMER (60 FPS cursor follow)
                _sync_window(ohwnd, force_repaint=False)
                return 0
            if msg == 0x0002:
                _user32.PostQuitMessage(0)
                return 0
            return _user32.DefWindowProcW(ohwnd, msg, wp, lp)

        cb = WNDPROC(wndproc)
        hinst = _kernel32.GetModuleHandleW(None)
        cls = f"ModotCoopHud_{os.getpid()}"
        wc = _WNDCLASSW(0, ctypes.cast(cb, ctypes.c_void_p), 0, 0, hinst, None, None, None, None, cls)
        _user32.RegisterClassW(ctypes.byref(wc))
        ex_style = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TOPMOST
        ohwnd = _user32.CreateWindowExW(ex_style, cls, "", 0x80000000, 0, 0, 1, 1, None, None, hinst, None)
        if not ohwnd:
            self._ready.set()
            return
        _user32.SetLayeredWindowAttributes(ohwnd, self.COLORKEY, 255, LWA_COLORKEY)
        # Modot 只用单窗 PrintWindow(target_hwnd) 抓目标应用，天然不包含兄弟置顶浮层；
        # 不再给光标文字胶囊加 WDA_EXCLUDEFROMCAPTURE，避免在 NVIDIA Overlay / 混合显卡 / 采集显示下整条隐身。
        _user32.SetTimer(ohwnd, self.TIMER_ID, 16, None)
        self._hwnd = int(ohwnd)
        self._tid = int(_kernel32.GetCurrentThreadId())
        self._ready.set()
        msg = wt.MSG()
        while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(ctypes.byref(msg))
            _user32.DispatchMessageW(ctypes.byref(msg))
        self._hwnd = 0

    def show(self, stage: str, label: str, *, progress: float | None = None, ttl_sec: float = 14.0) -> None:
        if self._disabled():
            return
        with self._lock:
            self._state = dict(
                stage=str(stage or "notice"),
                label=str(label or "")[:96],
                progress=(float(progress) if progress is not None else None),
                expiresAt=time.monotonic() + max(0.4, min(float(ttl_sec), 30.0)),
            )
        if self._ensure_started():
            try:
                _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
            except Exception:
                pass

    def show_background(self, label: str, *, ttl_sec: float = 2.4) -> None:
        """在后台读屏/后台滚轮等未占键鼠步骤时，于真实光标正下方展示轻提示；绝不覆盖更高优先级的键鼠占用/归还态。"""
        if self._disabled():
            return
        now_m = time.monotonic()
        with self._lock:
            cur = self._state
            if cur and now_m < float(cur.get("expiresAt") or 0) and str(cur.get("stage") or "") in self._HIGH_PRIORITY_STAGES:
                return
            self._state = dict(
                stage="background",
                label=str(label or "")[:96],
                progress=None,
                expiresAt=now_m + max(0.4, min(float(ttl_sec), 30.0)),
            )
        if self._ensure_started():
            try:
                _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
            except Exception:
                pass

    def clear_background(self) -> None:
        """仅清除后台查看/后台滚动轻提示，保留短暂的「已归还键鼠」确认条自然消失。"""
        changed = False
        with self._lock:
            if self._state and str(self._state.get("stage") or "") == "background":
                self._state = None
                changed = True
        if changed and self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
            except Exception:
                pass

    def clear(self) -> None:
        with self._lock:
            self._state = None
        if self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, self.MSG_UPDATE, 0, 0)
            except Exception:
                pass

    def close(self) -> None:
        self.clear()
        if self._hwnd:
            try:
                _user32.PostMessageW(self._hwnd, 0x0010, 0, 0)
            except Exception:
                pass
        if self._tid:
            try:
                _user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.6)
        self._hwnd = 0
        self._tid = 0
