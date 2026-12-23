#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""主桌面「协作式让路 + 原地续跑 + 闪借还原」控制模块。

设计边界（纯标准库 + ctypes，无第三方依赖）：
    - 空闲缝隙检测：综合 `GetLastInputInfo`、`GetAsyncKeyState` 与 `GetGUIThreadInfo`，
      准确避开人类正在移动鼠标、连打字、按住拖拽、右键菜单、下拉菜单与窗口缩放；
    - 自我输入屏蔽：记录 Modot 自身 `SendInput` 完成时的系统 tick，避免把自己的动作误判为人类活跃；
    - 首次借用预告：进入新一轮真键鼠借用前给出短时非侵入预告（默认 0.8s），期间按 Esc 立刻中止、
      动鼠标/敲键盘自动转入礼貌等待；
    - 零拔河与焦点双还原：闪借完成后仅在“原本焦在用户窗口、被本次动作临时切到目标窗”时才把前台焦点
      归还给原窗口；用户晃鼠标打断时绝不把光标往回拽；
    - 纯后台滚轮试探：递归定位目标窗内子句柄并发送 `WM_MOUSEWHEEL`，若画面真滚动则全程 0 碰鼠标。
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes as wt
import hashlib
import io
import json
import os
from pathlib import Path
import struct
import sys
import time
import zlib

IS_WINDOWS = sys.platform == "win32"

WM_MOUSEWHEEL = 0x020A
PW_RENDERFULLCONTENT = 0x00000002
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4

GUI_INMOVESIZE = 0x00000002
GUI_INMENUMODE = 0x00000004
GUI_SYSTEMMENUMODE = 0x00000008
GUI_POPUPMENUMODE = 0x00000010
GUI_BUSY_FLAGS = GUI_INMOVESIZE | GUI_INMENUMODE | GUI_SYSTEMMENUMODE | GUI_POPUPMENUMODE

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004

# 默认协作参数（毫秒）
DEFAULT_MOUSE_IDLE_MS = 450
DEFAULT_TYPING_IDLE_MS = 950
DEFAULT_NOTICE_MS = 1500
DEFAULT_NOTICE_COOLDOWN_SEC = 10.0
DEFAULT_MAX_WAIT_MS = 12000
DEFAULT_MAX_YIELDS = 5
SELF_INPUT_TICK_WINDOW_MS = 90
RELEASED_BANNER_TTL_SEC = 4.5

_ACTIVE_VKS = (0x01, 0x02, 0x04, 0x10, 0x11, 0x12)  # LBUTTON, RBUTTON, MBUTTON, SHIFT, CTRL, ALT
_VK_ESCAPE = 0x1B


if IS_WINDOWS:
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

    class GUITHREADINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("flags", wt.DWORD),
            ("hwndActive", wt.HWND),
            ("hwndFocus", wt.HWND),
            ("hwndCapture", wt.HWND),
            ("hwndMenuOwner", wt.HWND),
            ("hwndMoveSize", wt.HWND),
            ("hwndCaret", wt.HWND),
            ("rcCaret", wt.RECT),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD),
            ("biWidth", wt.LONG),
            ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD),
            ("biBitCount", wt.WORD),
            ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD),
            ("biXPelsPerMeter", wt.LONG),
            ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD),
            ("biClrImportant", wt.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    try:
        _dwmapi = ctypes.windll.dwmapi
    except Exception:
        _dwmapi = None

    _user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
    _user32.GetLastInputInfo.restype = wt.BOOL
    _user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]
    _user32.GetGUIThreadInfo.restype = wt.BOOL
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.SetForegroundWindow.argtypes = [wt.HWND]
    _user32.SetForegroundWindow.restype = wt.BOOL
    _user32.BringWindowToTop.argtypes = [wt.HWND]
    _user32.BringWindowToTop.restype = wt.BOOL
    _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
    _user32.SetWindowPos.restype = wt.BOOL
    _user32.AllowSetForegroundWindow.argtypes = [wt.DWORD]
    _user32.AllowSetForegroundWindow.restype = wt.BOOL
    _user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    _user32.AttachThreadInput.restype = wt.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wt.DWORD
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetDC.argtypes = [wt.HWND]
    _user32.GetDC.restype = wt.HDC
    _user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    _user32.PrintWindow.restype = wt.BOOL
    _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.PostMessageW.restype = wt.BOOL
    _user32.ScreenToClient.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    _user32.ScreenToClient.restype = wt.BOOL
    _user32.ChildWindowFromPointEx.argtypes = [wt.HWND, wt.POINT, wt.UINT]
    _user32.ChildWindowFromPointEx.restype = wt.HWND
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    _user32.GetCursorPos.restype = wt.BOOL
    _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    _gdi32.CreateCompatibleDC.restype = wt.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    _gdi32.SelectObject.restype = wt.HGDIOBJ
    _gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.DeleteObject.restype = wt.BOOL
    _gdi32.DeleteDC.argtypes = [wt.HDC]
    _gdi32.DeleteDC.restype = wt.BOOL
    _kernel32.GetTickCount.restype = wt.DWORD
    _kernel32.GetCurrentThreadId.restype = wt.DWORD

_DPI_INIT = False


def _ensure_dpi_aware() -> None:
    global _DPI_INIT
    if _DPI_INIT or not IS_WINDOWS:
        return
    _DPI_INIT = True
    try:
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wt.BOOL
        if _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
            return
    except Exception:
        pass
    try:
        _user32.SetProcessDPIAware()
    except Exception:
        pass


def _encode_bgra_fallback_png(bgra: bytes, width: int, height: int) -> bytes:
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        row = bgra[y * stride:(y + 1) * stride]
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::4]
        rgb[1::3] = row[1::4]
        rgb[2::3] = row[0::4]
        raw.extend(rgb)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw), 1)) + _chunk(b"IEND", b"")


def capture_window_live_frame(hwnd: int, *, max_width: int = 784, quality: int = 78) -> dict:
    """进程内纯只读实时单窗抓帧（~10ms，0 UIA、0 抢焦点、跨进程可用、不与执行助手抢锁）。"""
    if not IS_WINDOWS:
        return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
    if not hwnd or not _user32.IsWindow(int(hwnd)):
        return dict(ok=False, errorCode="window_closed", windowState="closed", error="目标窗口已关闭")
    if _user32.IsIconic(int(hwnd)):
        return dict(ok=False, errorCode="window_minimized", windowState="minimized", error="目标窗口已最小化")

    _ensure_dpi_aware()
    rc = wt.RECT()
    if not _user32.GetWindowRect(int(hwnd), ctypes.byref(rc)):
        return dict(ok=False, errorCode="capture_failed", error="无法读取目标窗口位置")
    w = max(0, int(rc.right - rc.left))
    h = max(0, int(rc.bottom - rc.top))
    if w <= 0 or h <= 0:
        return dict(ok=False, errorCode="empty_window_size", error="目标窗口尺寸为空")

    fg = int(_user32.GetForegroundWindow() or 0)
    state = "visible" if int(hwnd) == fg else "visible_background"
    n_len = int(_user32.GetWindowTextLengthW(int(hwnd)) or 0)
    title = ""
    if n_len > 0:
        tbuf = ctypes.create_unicode_buffer(n_len + 2)
        _user32.GetWindowTextW(int(hwnd), tbuf, len(tbuf))
        title = tbuf.value

    hdc_win = _user32.GetDC(0)
    if not hdc_win:
        return dict(ok=False, errorCode="capture_failed", error="无法获取屏幕设备上下文")
    hdc_mem = _gdi32.CreateCompatibleDC(hdc_win)
    hbmp = _gdi32.CreateCompatibleBitmap(hdc_win, w, h)
    old = _gdi32.SelectObject(hdc_mem, hbmp)
    try:
        if not bool(_user32.PrintWindow(int(hwnd), hdc_mem, PW_RENDERFULLCONTENT)):
            return dict(ok=False, errorCode="capture_failed", error="单窗实时抓帧失败")
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        buf = (ctypes.c_ubyte * (w * h * 4))()
        rows = _gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
        if rows <= 0:
            return dict(ok=False, errorCode="capture_readback_failed", error="单窗像素读取失败")
        raw_bgra = bytes(buf)
    finally:
        _gdi32.SelectObject(hdc_mem, old)
        _gdi32.DeleteObject(hbmp)
        _gdi32.DeleteDC(hdc_mem)
        _user32.ReleaseDC(0, hdc_win)

    out_w, out_h = w, h
    mime = "image/jpeg"
    encoded_bytes: bytes
    try:
        from PIL import Image
        img = Image.frombuffer("RGB", (w, h), raw_bgra, "raw", "BGRX", 0, 1)
        if max_width > 0 and img.width > max_width:
            nh = max(1, int(round(img.height * (max_width / img.width))))
            img = img.resize((max_width, nh), Image.Resampling.BILINEAR)
        out_w, out_h = img.size
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=max(50, min(92, int(quality))))
        encoded_bytes = out_buf.getvalue()
    except Exception:
        encoded_bytes = _encode_bgra_fallback_png(raw_bgra, w, h)
        mime = "image/png"

    return dict(
        ok=True,
        live=True,
        mime=mime,
        width=out_w,
        height=out_h,
        windowBounds=dict(x=int(rc.left), y=int(rc.top), w=w, h=h),
        windowState=state,
        title=title,
        version=hashlib.sha1(encoded_bytes).hexdigest()[:12],
        dataUrl=f"data:{mime};base64," + base64.b64encode(encoded_bytes).decode("ascii"),
    )


def _tick_diff_u32(now_tick: int, prev_tick: int) -> int:
    return (int(now_tick) - int(prev_tick)) & 0xFFFFFFFF


def write_coop_status(status_path: str | Path | None, payload: dict | None) -> None:
    """原子更新协作状态伴生文件（供悬浮监看小窗与主界面毫秒级同步预告/让路态）。"""
    if not status_path:
        return
    p = Path(status_path)
    try:
        if not payload:
            if p.exists():
                p.unlink()
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        body = dict(payload, updatedAt=time.time())
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def read_coop_status(status_path: str | Path | None, *, max_age_sec: float = 15.0) -> dict | None:
    """读取尚未过期的协作状态伴生文件（支持短暂归还提示的 expiresAt 自动过期）。"""
    if not status_path:
        return None
    p = Path(status_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        now = time.time()
        expires_at = data.get("expiresAt")
        if expires_at is not None and now > float(expires_at):
            return None
        updated = float(data.get("updatedAt") or 0.0)
        if updated > 0 and (now - updated) > max_age_sec:
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def find_deepest_child_at_screen_point(hwnd: int, screen_x: int, screen_y: int, *, user32=None) -> int:
    """即便目标窗口被遮挡在后台，也按窗口层级定位屏幕坐标下最深层的子控件句柄。"""
    if not IS_WINDOWS or not hwnd:
        return int(hwnd or 0)
    u32 = user32 or _user32
    cur = int(hwnd)
    for _ in range(12):
        pt = wt.POINT(int(screen_x), int(screen_y))
        try:
            if not u32.ScreenToClient(cur, ctypes.byref(pt)):
                break
            nxt = int(u32.ChildWindowFromPointEx(
                cur, pt, CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
            ) or 0)
        except Exception:
            break
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def send_background_wheel(
    hwnd: int,
    screen_x: int,
    screen_y: int,
    delta: int,
    *,
    user32=None,
    tick_delay_sec: float = 0.012,
) -> bool:
    """向目标窗口（及其深层子窗口）投递离散 120 刻度纯后台 WM_MOUSEWHEEL，防止 Qt/微信把单次大 delta 合并成一步。"""
    if not IS_WINDOWS or not hwnd:
        return False
    u32 = user32 or _user32
    target = find_deepest_child_at_screen_point(hwnd, screen_x, screen_y, user32=u32)
    lparam = ((int(screen_y) & 0xFFFF) << 16) | (int(screen_x) & 0xFFFF)
    total = int(delta or 0)
    if total == 0:
        return False
    sign = 1 if total > 0 else -1
    rem = abs(total)
    ticks: list[int] = []
    if rem <= 120:
        ticks.append(total)
    else:
        while rem > 0 and len(ticks) < 10:
            step = min(120, rem)
            ticks.append(sign * step)
            rem -= step
    sent_any = False
    for idx, t_delta in enumerate(ticks):
        wparam = ((int(t_delta) & 0xFFFF) << 16)
        sent_tick = False
        try:
            sent_tick = bool(u32.PostMessageW(target, WM_MOUSEWHEEL, wparam, lparam))
        except Exception:
            sent_tick = False
        if target != hwnd:
            try:
                sent_tick = bool(u32.PostMessageW(int(hwnd), WM_MOUSEWHEEL, wparam, lparam)) or sent_tick
            except Exception:
                pass
        sent_any = sent_any or sent_tick
        if idx + 1 < len(ticks) and tick_delay_sec > 0:
            time.sleep(tick_delay_sec)
    return sent_any


def activate_window_briefly(hwnd: int, *, user32=None, kernel32=None) -> bool:
    """仅在协作闪借确认用户空闲且需前台键盘焦点时，礼貌激活目标窗口（保证释放 AttachThreadInput）。"""
    if not IS_WINDOWS or not hwnd:
        return False
    u32 = user32 or _user32
    k32 = kernel32 or _kernel32
    try:
        if not u32.IsWindow(hwnd) or u32.IsIconic(hwnd):
            return False
        fg = int(u32.GetForegroundWindow() or 0)
        if fg == hwnd:
            return True
        if u32.SetForegroundWindow(hwnd) and int(u32.GetForegroundWindow() or 0) == hwnd:
            return True
        try:
            if hasattr(u32, "AllowSetForegroundWindow"):
                u32.AllowSetForegroundWindow(0xFFFFFFFF)
        except Exception:
            pass
        fg_tid = int(u32.GetWindowThreadProcessId(fg, None) or 0) if fg else 0
        dst_tid = int(u32.GetWindowThreadProcessId(hwnd, None) or 0)
        cur_tid = int(k32.GetCurrentThreadId() or 0)
        attached: list[tuple[int, int]] = []
        try:
            if fg_tid and fg_tid != cur_tid and u32.AttachThreadInput(cur_tid, fg_tid, True):
                attached.append((cur_tid, fg_tid))
            if dst_tid and dst_tid != cur_tid and dst_tid != fg_tid and u32.AttachThreadInput(cur_tid, dst_tid, True):
                attached.append((cur_tid, dst_tid))
            u32.BringWindowToTop(hwnd)
            u32.SetForegroundWindow(hwnd)
        finally:
            for a, b in reversed(attached):
                try:
                    u32.AttachThreadInput(a, b, False)
                except Exception:
                    pass
        if int(u32.GetForegroundWindow() or 0) == hwnd:
            return True
        # Windows 11 跨应用前台锁兜底：短促置顶再撤销置顶，确保目标窗真正抬到其他普通窗口之上（如微信切 QQ）
        try:
            if hasattr(u32, "SetWindowPos"):
                swp_flags = 0x0002 | 0x0001 | 0x0040  # SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
                u32.SetWindowPos(hwnd, wt.HWND(-1), 0, 0, 0, 0, swp_flags)
                u32.SetWindowPos(hwnd, wt.HWND(-2), 0, 0, 0, 0, swp_flags)
                u32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return int(u32.GetForegroundWindow() or 0) == hwnd
    except Exception:
        return False


def restore_foreground_window(prev_hwnd: int, target_hwnd: int | None, *, user32=None, kernel32=None) -> bool:
    """仅在「原本在用户窗口 prev_hwnd、且本次动作把焦点临时切到了 target_hwnd」时归还焦点。

    若用户已主动切去第三个窗口，或原本就在 target_hwnd，则绝不反向抢夺焦点。
    """
    if not IS_WINDOWS or not prev_hwnd or prev_hwnd == target_hwnd:
        return False
    u32 = user32 or _user32
    try:
        if not u32.IsWindow(prev_hwnd):
            return False
        cur_fg = int(u32.GetForegroundWindow() or 0)
        if target_hwnd and cur_fg != int(target_hwnd):
            return False
        if cur_fg == int(prev_hwnd):
            return False
    except Exception:
        return False
    return activate_window_briefly(int(prev_hwnd), user32=u32, kernel32=kernel32)


class CooperativeInputController:
    """协作式键鼠调度器：管理自我输入屏蔽、空闲缝隙探测、菜单/拖拽保护与首次预告。"""

    def __init__(self, *, user32=None, kernel32=None, clock=None, sleeper=None) -> None:
        self._user32 = user32
        self._kernel32 = kernel32
        self._clock = clock or time.monotonic
        self._sleep = sleeper or time.sleep
        self._last_self_tick: int | None = None
        self._last_self_cursor: tuple[int, int] | None = None
        self._last_borrow_at: float = 0.0

    def _u32(self):
        return self._user32 if self._user32 is not None else (_user32 if IS_WINDOWS else None)

    def _k32(self):
        return self._kernel32 if self._kernel32 is not None else (_kernel32 if IS_WINDOWS else None)

    def mark_synthetic_input_done(self) -> None:
        """记录 Modot 刚刚发送完合成输入，防止下一次立刻把自己误当成人类操作。"""
        self._last_borrow_at = float(self._clock())
        if not IS_WINDOWS and self._k32() is None:
            return
        k32 = self._k32()
        u32 = self._u32()
        try:
            tick = k32.GetTickCount()
            if isinstance(tick, int):
                self._last_self_tick = tick & 0xFFFFFFFF
        except Exception:
            pass
        try:
            pt = wt.POINT()
            if u32 and u32.GetCursorPos(ctypes.byref(pt)):
                self._last_self_cursor = (int(pt.x), int(pt.y))
        except Exception:
            pass

    def is_escape_pressed(self) -> bool:
        u32 = self._u32()
        if u32 is None:
            return False
        try:
            state = u32.GetAsyncKeyState(_VK_ESCAPE)
            return bool(isinstance(state, int) and (state & 0x8000))
        except Exception:
            return False

    def has_held_user_keys(self) -> bool:
        u32 = self._u32()
        if u32 is None:
            return False
        for vk in _ACTIVE_VKS:
            try:
                state = u32.GetAsyncKeyState(vk)
                if isinstance(state, int) and (state & 0x8000):
                    return True
            except Exception:
                continue
        return False

    def is_gui_menu_or_drag_active(self) -> bool:
        """检查前台窗口是否正打开右键菜单、下拉菜单或处于拖动/缩放窗口边框状态。"""
        u32 = self._u32()
        if u32 is None:
            return False
        try:
            gti = GUITHREADINFO()
            gti.cbSize = ctypes.sizeof(GUITHREADINFO)
            ok = u32.GetGUIThreadInfo(0, ctypes.byref(gti))
            if not ok:
                return False
            flags = int(gti.flags) if isinstance(gti.flags, int) else 0
            if flags & GUI_BUSY_FLAGS:
                return True
            if int(gti.hwndMenuOwner or 0) != 0:
                return True
            if int(gti.hwndMoveSize or 0) != 0:
                return True
        except Exception:
            return False
        return False

    def user_idle_ms(self) -> int | None:
        """返回距离用户最后一次物理输入经过的毫秒数；若命中自身合成输入尾迹则返回 None（表示无新人类输入）。"""
        u32 = self._u32()
        k32 = self._k32()
        if u32 is None or k32 is None:
            return None
        try:
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if not u32.GetLastInputInfo(ctypes.byref(lii)):
                return None
            last_tick = int(lii.dwTime)
            now_tick = k32.GetTickCount()
            if not isinstance(now_tick, int) or last_tick <= 0:
                return None
            if self._last_self_tick is not None:
                fwd = _tick_diff_u32(last_tick, self._last_self_tick)
                bwd = _tick_diff_u32(self._last_self_tick, last_tick)
                if fwd <= SELF_INPUT_TICK_WINDOW_MS or bwd <= SELF_INPUT_TICK_WINDOW_MS:
                    # 仅当鼠标也未明显离开上次归位点时，才视为仍是 Modot 自己的合成输入
                    moved = False
                    if self._last_self_cursor is not None:
                        pt = wt.POINT()
                        if u32.GetCursorPos(ctypes.byref(pt)):
                            if abs(int(pt.x) - self._last_self_cursor[0]) > 4 or abs(int(pt.y) - self._last_self_cursor[1]) > 4:
                                moved = True
                    if not moved:
                        return None
            return _tick_diff_u32(now_tick, last_tick)
        except Exception:
            return None

    def user_busy_reason(self, required_idle_ms: int) -> str:
        """返回用户当前忙碌原因：'' 表示处于可安全闪借的空闲缝隙。"""
        if self.has_held_user_keys():
            return "held_input"
        if self.is_gui_menu_or_drag_active():
            return "gui_menu_or_drag"
        idle = self.user_idle_ms()
        if idle is not None and idle < max(0, int(required_idle_ms)):
            return "recent_input"
        return ""

    def needs_pre_notice(self, *, cooldown_sec: float = DEFAULT_NOTICE_COOLDOWN_SEC) -> bool:
        if self._last_borrow_at <= 0.0:
            return True
        return (float(self._clock()) - self._last_borrow_at) >= max(0.0, float(cooldown_sec))

    def wait_for_slot(
        self,
        *,
        required_idle_ms: int = DEFAULT_MOUSE_IDLE_MS,
        notice_ms: int = 0,
        max_wait_ms: int = DEFAULT_MAX_WAIT_MS,
        poll_sec: float = 0.025,
        on_state=None,
        on_progress=None,
        target_title: str = "",
        will_take_foreground: bool = False,
    ) -> dict:
        """等待可安全接管的空闲窗口，并展示清晰的倒计时预告（尤其在需要切换前台之前）。

        返回值：
            - `{"ok": True, "waitedMs": int, "noticed": bool}`：已获得操作窗口；
            - `{"ok": False, "reason": "physical_key_esc" | "user_busy_timeout", "waitedMs": int}`。
        """
        started = float(self._clock())
        deadline = started + max(0.05, float(max_wait_ms) / 1000.0)
        noticed = False
        last_emitted = ""

        def _emit(stage: str, label: str, progress: float | None = None) -> None:
            nonlocal last_emitted
            pct_key = "" if progress is None else str(int(round(progress * 20)))
            key = f"{stage}:{label}:{pct_key}"
            if key != last_emitted:
                last_emitted = key
                if on_state:
                    try:
                        on_state(stage, label)
                    except Exception:
                        pass
                if on_progress:
                    try:
                        on_progress(stage, label, progress)
                    except Exception:
                        pass

        title_short = target_title[:10].strip() if target_title else ""

        # 阶段 1：切前台或首次借用键鼠前的简短倒计时预告（默认 1.5s），期间按 Esc 取消、动鼠/敲键立即暂缓
        if notice_ms > 0:
            noticed = True
            total_sec = max(0.05, float(notice_ms) / 1000.0)
            notice_end = float(self._clock()) + total_sec
            while True:
                now = float(self._clock())
                rem_sec = max(0.0, notice_end - now)
                rem_display = max(0.1, round(rem_sec, 1)) if rem_sec > 0.0 else 0.0
                ratio = max(0.0, min(1.0, rem_sec / total_sec))
                if will_take_foreground:
                    lbl = f"{title_short} 需要前台 · {rem_display:.1f}s" if title_short else f"需要前台 · {rem_display:.1f}s"
                else:
                    lbl = f"{title_short} 需要键鼠 · {rem_display:.1f}s" if title_short else f"需要键鼠 · {rem_display:.1f}s"
                _emit("notice", lbl, ratio)
                if self.is_escape_pressed():
                    waited = int(round((float(self._clock()) - started) * 1000))
                    return dict(ok=False, reason="physical_key_esc", waitedMs=waited, noticed=noticed)
                busy = self.user_busy_reason(min(220, required_idle_ms))
                if busy:
                    # 预告期间用户动了手，立即切到礼貌等待阶段（键鼠仍归用户）
                    break
                if now >= notice_end or now >= deadline:
                    break
                self._sleep(poll_sec)

        # 阶段 2：等待用户空闲缝隙（避开移动、打字、按键拖动、菜单/弹窗）
        while True:
            if self.is_escape_pressed():
                waited = int(round((float(self._clock()) - started) * 1000))
                return dict(ok=False, reason="physical_key_esc", waitedMs=waited, noticed=noticed)
            busy = self.user_busy_reason(required_idle_ms)
            if not busy:
                waited = int(round((float(self._clock()) - started) * 1000))
                return dict(ok=True, waitedMs=waited, noticed=noticed)
            if float(self._clock()) >= deadline:
                waited = int(round((float(self._clock()) - started) * 1000))
                return dict(ok=False, reason="user_busy_timeout", busyReason=busy, waitedMs=waited, noticed=noticed)
            if busy == "gui_menu_or_drag":
                _emit("yielding", "菜单中 · 键鼠归你", None)
            else:
                _emit("yielding", "已让出 · 等你停手", None)
            self._sleep(poll_sec)
