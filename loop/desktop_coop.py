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
import threading
import time
import zlib

IS_WINDOWS = sys.platform == "win32"

WM_MOUSEWHEEL = 0x020A
WM_QUIT = 0x0012
WM_USER = 0x0400
WM_BRAKE_HEARTBEAT = WM_USER + 0x7B
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
THREAD_PRIORITY_ABOVE_NORMAL = 1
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

# 刹车监控参数（M2-4）
BRAKE_MODE_HOOK = "hook"
BRAKE_MODE_FALLBACK_POLLING = "fallback_polling"
BRAKE_POLL_INTERVAL_SEC = 0.020
BRAKE_HEARTBEAT_INTERVAL_SEC = 0.060
BRAKE_HEARTBEAT_TIMEOUT_SEC = 0.200
BRAKE_ECHO_TIMEOUT_SEC = 0.120
BRAKE_CURSOR_DELTA_PX = 4
BRAKE_DEGRADED_WARNING = (
    "低级键鼠钩子不可用或已失效，已自动降级为 20ms 高频轮询刹车"
    "（移动鼠标或按 Esc 仍可随时中止）。"
)

_ACTIVE_VKS = (0x01, 0x02, 0x04, 0x10, 0x11, 0x12)  # LBUTTON, RBUTTON, MBUTTON, SHIFT, CTRL, ALT
_MOUSE_BUTTON_VKS = (0x01, 0x02, 0x04)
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

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wt.POINT),
            ("mouseData", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD),
            ("scanCode", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.c_size_t),
        ]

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
    _user32.SetWindowsHookExW.restype = wt.HHOOK
    _user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    _user32.CallNextHookEx.restype = ctypes.c_ssize_t
    _user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    _user32.UnhookWindowsHookEx.restype = wt.BOOL
    _user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
    _user32.GetMessageW.restype = wt.BOOL
    _user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
    _user32.PeekMessageW.restype = wt.BOOL
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.TranslateMessage.restype = wt.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
    _user32.DispatchMessageW.restype = ctypes.c_ssize_t
    _user32.PostThreadMessageW.argtypes = [wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.PostThreadMessageW.restype = wt.BOOL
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
    _kernel32.GetCurrentThread.restype = wt.HANDLE
    _kernel32.SetThreadPriority.argtypes = [wt.HANDLE, ctypes.c_int]
    _kernel32.SetThreadPriority.restype = wt.BOOL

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

    capture_method = "print_window"
    wgc_png: bytes | None = None
    try:
        from loop.desktop_cu.som_wgc import verify_or_fallback_bgra
        fb = verify_or_fallback_bgra(
            int(hwnd), raw_bgra, w, h,
            encode_png=_encode_bgra_fallback_png,
            encode_output_png=False,
        )
        if not fb.get("ok"):
            return fb
        capture_method = str(fb.get("captureMethod") or "print_window")
        if capture_method == "wgc_fallback" and fb.get("pngBytes"):
            wgc_png = bytes(fb["pngBytes"])
    except Exception:
        pass

    out_w, out_h = w, h
    mime = "image/jpeg"
    encoded_bytes: bytes
    try:
        from PIL import Image
        if wgc_png is not None:
            with Image.open(io.BytesIO(wgc_png)) as opened:
                img = opened.convert("RGB")
        else:
            img = Image.frombuffer("RGB", (w, h), raw_bgra, "raw", "BGRX", 0, 1)
        if max_width > 0 and img.width > max_width:
            nh = max(1, int(round(img.height * (max_width / img.width))))
            img = img.resize((max_width, nh), Image.Resampling.BILINEAR)
        out_w, out_h = img.size
        out_buf = io.BytesIO()
        img.save(out_buf, format="JPEG", quality=max(50, min(92, int(quality))))
        encoded_bytes = out_buf.getvalue()
    except Exception:
        encoded_bytes = wgc_png if wgc_png is not None else _encode_bgra_fallback_png(raw_bgra, w, h)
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
        captureMethod=capture_method,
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


class PhysicalBrakeMonitor:
    """高可靠物理刹车监控器：专用轻量低级钩子线程 + 周期存活看门狗 + 20ms 高频轮询自动降级。

    特性：
        - 专用轻量线程运行低级钩子消息泵，回调内零日志/零 IO/零锁/零重型对象，仅比对
          dwExtraInfo/事件类型/VK_ESCAPE 并置标，避免触发 Windows LowLevelHooksTimeout 被静默摘钩；
        - 伴生看门狗每 20ms 检查钩子消息泵心跳（WM_BRAKE_HEARTBEAT）、合成事件回显，以及
          GetLastInputInfo / 光标位移 / GetAsyncKeyState(VK_ESCAPE) 交叉复核；
        - 装钩失败、心跳超时、线程异常退出或静默摘钩时，立刻降级为 20ms 高频轮询模式
          （brakeMode="fallback_polling", hookHealthy=False）并输出 brakeDegradedWarning。
    """

    def __init__(
        self,
        *,
        input_tag: int,
        on_abort,
        on_degrade=None,
        user32=None,
        kernel32=None,
        clock=None,
        poll_interval_sec: float = BRAKE_POLL_INTERVAL_SEC,
        heartbeat_interval_sec: float = BRAKE_HEARTBEAT_INTERVAL_SEC,
        heartbeat_timeout_sec: float = BRAKE_HEARTBEAT_TIMEOUT_SEC,
        echo_timeout_sec: float = BRAKE_ECHO_TIMEOUT_SEC,
        cursor_delta_px: int = BRAKE_CURSOR_DELTA_PX,
        self_tick_window_ms: int = SELF_INPUT_TICK_WINDOW_MS,
        enable_hooks: bool = True,
    ) -> None:
        self._input_tag = int(input_tag)
        self._on_abort = on_abort
        self._on_degrade = on_degrade
        self._user32 = user32 if user32 is not None else (_user32 if IS_WINDOWS else None)
        self._kernel32 = kernel32 if kernel32 is not None else (_kernel32 if IS_WINDOWS else None)
        self._clock = clock or time.monotonic
        self._poll_interval_sec = max(0.005, float(poll_interval_sec))
        self._heartbeat_interval_sec = max(0.015, float(heartbeat_interval_sec))
        self._heartbeat_timeout_sec = max(0.040, float(heartbeat_timeout_sec))
        self._echo_timeout_sec = max(0.030, float(echo_timeout_sec))
        self._cursor_delta_px = max(1, int(cursor_delta_px))
        self._self_tick_window_ms = max(10, int(self_tick_window_ms))
        self._enable_hooks = bool(enable_hooks)

        self._state_lock = threading.Lock()
        self._stop_ev = threading.Event()
        self._hook_ready = threading.Event()

        # 钩子热路径无锁单槽状态盒
        self._aborted_flag: list[bool] = [False]
        self._hook_reason_box: list[str] = [""]
        self._mouse_echo_box: list[int] = [0]
        self._kb_echo_box: list[int] = [0]
        self._mouse_ext_box: list[int] = [0]
        self._kb_ext_box: list[int] = [0]

        self._brake_mode: str = BRAKE_MODE_HOOK
        self._hook_healthy: bool = True
        self._degraded_reason: str = ""
        self._brake_degraded_warning: str = ""
        self._abort_reason: str = ""
        self._abort_source: str = ""
        self._abort_detected_at: float = 0.0

        self._hook_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._hook_tid: int = 0
        self._hooks_installed: bool = False
        self._pump_exit_reason: str = ""

        self._started_at: float = 0.0
        self._heartbeat_seq: int = 0
        self._heartbeat_ack_count: int = 0
        self._last_heartbeat_sent_mono: float = 0.0
        self._last_heartbeat_ack_mono: float = 0.0

        # 合成输入基线与静默摘钩交叉检测状态
        self._in_flight_synthetic: int = 0
        self._last_synthetic_mono: float = 0.0
        self._last_synthetic_tick: int | None = None
        self._synthetic_tick_consumed: bool = True
        self._last_known_tick: int | None = None
        self._last_known_cursor: tuple[int, int] | None = None
        self._expected_cursor: tuple[int, int] | None = None
        self._mouse_sent_mono: float = 0.0
        self._mouse_pending_echo_since: float = 0.0
        self._mouse_echo_baseline: int = 0
        self._kb_pending_echo_since: float = 0.0
        self._kb_echo_baseline: int = 0

        self._self_esc_held: bool = False
        self._self_esc_released_at: float = -10.0
        self._self_mouse_btn_held: bool = False
        self._self_mouse_btn_released_at: float = -10.0

        self._pending_unhook_reason: str = ""
        self._pending_unhook_since: float = 0.0
        self._pending_unhook_ext_count: int = 0
        self._watchdog_ticks: int = 0

    def _status_unlocked(self) -> dict:
        out = {
            "brakeMode": self._brake_mode,
            "hookHealthy": bool(self._hook_healthy),
            "degradedReason": self._degraded_reason,
            "brakeDegradedWarning": self._brake_degraded_warning,
        }
        reason = self._abort_reason or self._hook_reason_box[0]
        source = self._abort_source or (BRAKE_MODE_HOOK if self._hook_reason_box[0] else "")
        if reason:
            out["abortReason"] = reason
            out["abortSource"] = source
        return out

    def status(self) -> dict:
        with self._state_lock:
            return self._status_unlocked()

    @property
    def brake_mode(self) -> str:
        return self._brake_mode

    @property
    def hook_healthy(self) -> bool:
        return self._hook_healthy

    @property
    def brake_degraded_warning(self) -> str:
        return self._brake_degraded_warning

    def _read_cursor(self) -> tuple[int, int] | None:
        u32 = self._user32
        if u32 is None:
            return None
        try:
            pt = wt.POINT()
            ok = u32.GetCursorPos(ctypes.byref(pt))
            if isinstance(ok, int) and not isinstance(ok, bool) and ok:
                return (int(pt.x), int(pt.y))
        except Exception:
            pass
        return None

    def _read_last_input_tick(self) -> int | None:
        u32 = self._user32
        if u32 is None or not IS_WINDOWS:
            return None
        try:
            fn = getattr(u32, "GetLastInputInfo", None)
            if fn is None:
                return None
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            ok = fn(ctypes.byref(lii))
            if isinstance(ok, int) and not isinstance(ok, bool) and ok:
                dw = int(lii.dwTime)
                if dw > 0:
                    return dw
        except Exception:
            pass
        return None

    def _read_tick_count(self) -> int | None:
        k32 = self._kernel32
        if k32 is None:
            return None
        try:
            t = k32.GetTickCount()
            if isinstance(t, int) and not isinstance(t, bool):
                return int(t) & 0xFFFFFFFF
        except Exception:
            pass
        return None

    def _is_vk_down(self, vk: int) -> bool:
        u32 = self._user32
        if u32 is None:
            return False
        try:
            st = u32.GetAsyncKeyState(int(vk))
            return bool(isinstance(st, int) and not isinstance(st, bool) and (st & 0x8000))
        except Exception:
            return False

    def _has_user_mouse_button_down(self, now: float) -> bool:
        if self._self_mouse_btn_held or (now - self._self_mouse_btn_released_at) <= 0.08:
            return False
        for vk in _MOUSE_BUTTON_VKS:
            if self._is_vk_down(vk):
                return True
        return False

    def _trigger_abort(self, reason: str, source: str) -> None:
        if self._aborted_flag[0]:
            return
        with self._state_lock:
            if self._aborted_flag[0]:
                return
            self._aborted_flag[0] = True
            self._abort_reason = str(reason)
            self._abort_source = str(source)
            self._abort_detected_at = float(self._clock())
        try:
            self._on_abort(reason)
        except Exception:
            pass

    def _degrade(self, reason: str) -> None:
        if not self._hook_healthy:
            return
        snapshot = None
        with self._state_lock:
            if not self._hook_healthy:
                return
            self._hook_healthy = False
            self._brake_mode = BRAKE_MODE_FALLBACK_POLLING
            self._degraded_reason = str(reason or "hook_unhealthy")
            self._brake_degraded_warning = BRAKE_DEGRADED_WARNING
            snapshot = self._status_unlocked()
        if self._on_degrade is not None and snapshot is not None:
            try:
                self._on_degrade(snapshot)
            except Exception:
                pass

    def begin_synthetic_input(
        self,
        kind: str,
        *,
        expected_cursor: tuple[int, int] | None = None,
        vk: int = 0,
        key_up: bool = False,
        mouse_button_down: bool = False,
        mouse_button_up: bool = False,
    ) -> None:
        now = float(self._clock())
        self._in_flight_synthetic += 1
        self._last_synthetic_mono = now
        self._last_synthetic_tick = self._read_tick_count()
        self._synthetic_tick_consumed = False
        if kind == "mouse":
            if expected_cursor is not None:
                self._expected_cursor = (int(expected_cursor[0]), int(expected_cursor[1]))
            if mouse_button_down:
                self._self_mouse_btn_held = True
            self._mouse_sent_mono = now
            if self._hook_healthy and self._mouse_pending_echo_since <= 0.0:
                self._mouse_echo_baseline = self._mouse_echo_box[0]
                self._mouse_pending_echo_since = now
        elif kind == "keyboard":
            if int(vk) == _VK_ESCAPE and not key_up:
                self._self_esc_held = True
            if self._hook_healthy and self._kb_pending_echo_since <= 0.0:
                self._kb_echo_baseline = self._kb_echo_box[0]
                self._kb_pending_echo_since = now

    def end_synthetic_input(
        self,
        kind: str,
        *,
        sent_ok: bool = True,
        expected_cursor: tuple[int, int] | None = None,
        vk: int = 0,
        key_up: bool = False,
        mouse_button_down: bool = False,
        mouse_button_up: bool = False,
    ) -> None:
        now = float(self._clock())
        self._last_synthetic_mono = now
        self._last_synthetic_tick = self._read_tick_count()
        if kind == "mouse":
            if mouse_button_up:
                self._self_mouse_btn_held = False
                self._self_mouse_btn_released_at = now
            cur = self._read_cursor()
            if cur is not None:
                self._last_known_cursor = cur
            if not sent_ok:
                self._mouse_pending_echo_since = 0.0
        elif kind == "keyboard":
            if int(vk) == _VK_ESCAPE and key_up:
                self._self_esc_held = False
                self._self_esc_released_at = now
            if not sent_ok:
                self._kb_pending_echo_since = 0.0
        cur_tick = self._read_last_input_tick()
        if cur_tick is not None:
            self._last_known_tick = cur_tick
            self._synthetic_tick_consumed = True
        self._in_flight_synthetic = max(0, self._in_flight_synthetic - 1)

    def _hook_pump_loop(self) -> None:
        u32 = self._user32
        k32 = self._kernel32
        if not IS_WINDOWS or u32 is None or k32 is None:
            self._hooks_installed = False
            self._hook_ready.set()
            return
        try:
            tid = k32.GetCurrentThreadId()
            self._hook_tid = int(tid) if isinstance(tid, int) and not isinstance(tid, bool) else 0
        except Exception:
            self._hook_tid = 0
        try:
            set_prio = getattr(k32, "SetThreadPriority", None)
            get_thr = getattr(k32, "GetCurrentThread", None)
            if set_prio is not None and get_thr is not None:
                h_thr = get_thr()
                if isinstance(h_thr, int) and not isinstance(h_thr, bool) and h_thr:
                    set_prio(h_thr, THREAD_PRIORITY_ABOVE_NORMAL)
        except Exception:
            pass
        # 预先建立当前线程消息队列，避免 watchdog 首次 PostThreadMessageW 命中竞态失败
        try:
            peek_fn = getattr(u32, "PeekMessageW", None)
            if peek_fn is not None:
                init_msg = wt.MSG()
                peek_fn(ctypes.byref(init_msg), None, 0, 0, 0)
        except Exception:
            pass

        cast = ctypes.cast
        ms_ptr_t = ctypes.POINTER(MSLLHOOKSTRUCT)
        kb_ptr_t = ctypes.POINTER(KBDLLHOOKSTRUCT)
        call_next = u32.CallNextHookEx
        tag = self._input_tag
        wm_move = WM_MOUSEMOVE
        wm_l = WM_LBUTTONDOWN
        wm_r = WM_RBUTTONDOWN
        wm_m = WM_MBUTTONDOWN
        wm_kd = WM_KEYDOWN
        wm_skd = WM_SYSKEYDOWN
        vk_esc = _VK_ESCAPE
        aborted_flag = self._aborted_flag
        hook_reason = self._hook_reason_box
        mouse_echo = self._mouse_echo_box
        kb_echo = self._kb_echo_box
        mouse_ext = self._mouse_ext_box
        kb_ext = self._kb_ext_box
        on_abort = self._on_abort

        # 钩子热路径完全无锁/无日志/无 IO：仅做字段比对与单槽置标，防止触发 LowLevelHooksTimeout
        def _mouse_cb(nCode, wParam, lParam):
            if nCode >= 0 and lParam:
                st = cast(lParam, ms_ptr_t).contents
                if st.dwExtraInfo == tag:
                    mouse_echo[0] += 1
                else:
                    mouse_ext[0] += 1
                    if not aborted_flag[0]:
                        if wParam == wm_move:
                            aborted_flag[0] = True
                            hook_reason[0] = "physical_mouse_move"
                            on_abort("physical_mouse_move")
                        elif wParam == wm_l or wParam == wm_r or wParam == wm_m:
                            aborted_flag[0] = True
                            hook_reason[0] = "physical_mouse_click"
                            on_abort("physical_mouse_click")
            return call_next(None, nCode, wParam, lParam)

        def _kb_cb(nCode, wParam, lParam):
            if nCode >= 0 and lParam:
                st = cast(lParam, kb_ptr_t).contents
                if st.dwExtraInfo == tag:
                    kb_echo[0] += 1
                else:
                    kb_ext[0] += 1
                    if not aborted_flag[0] and (wParam == wm_kd or wParam == wm_skd):
                        reason = "physical_key_esc" if st.vkCode == vk_esc else "physical_key_press"
                        aborted_flag[0] = True
                        hook_reason[0] = reason
                        on_abort(reason)
            return call_next(None, nCode, wParam, lParam)

        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)
        m_proc = HOOKPROC(_mouse_cb)
        k_proc = HOOKPROC(_kb_cb)
        hm = 0
        hk = 0
        try:
            hm = u32.SetWindowsHookExW(WH_MOUSE_LL, m_proc, None, 0) or 0
            hk = u32.SetWindowsHookExW(WH_KEYBOARD_LL, k_proc, None, 0) or 0
        except Exception:
            hm = hm or 0
            hk = hk or 0

        if not hm or not hk:
            if hm:
                try:
                    u32.UnhookWindowsHookEx(hm)
                except Exception:
                    pass
            if hk:
                try:
                    u32.UnhookWindowsHookEx(hk)
                except Exception:
                    pass
            self._hooks_installed = False
            self._hook_ready.set()
            return

        self._hooks_installed = True
        self._last_heartbeat_ack_mono = float(self._clock())
        self._hook_ready.set()

        msg = wt.MSG()
        get_msg = u32.GetMessageW
        trans_msg = u32.TranslateMessage
        disp_msg = u32.DispatchMessageW
        clock_fn = self._clock
        hb_msg = WM_BRAKE_HEARTBEAT
        try:
            while not self._stop_ev.is_set():
                rc = get_msg(ctypes.byref(msg), None, 0, 0)
                if not isinstance(rc, int) or isinstance(rc, bool):
                    self._pump_exit_reason = "hook_pump_error"
                    break
                if rc < 0:
                    self._pump_exit_reason = "hook_pump_error"
                    break
                if rc == 0:
                    self._pump_exit_reason = "hook_pump_exited"
                    break
                if msg.message == hb_msg:
                    self._last_heartbeat_ack_mono = float(clock_fn())
                    self._heartbeat_ack_count += 1
                    continue
                trans_msg(ctypes.byref(msg))
                disp_msg(ctypes.byref(msg))
        except Exception:
            self._pump_exit_reason = "hook_pump_error"
        finally:
            if hm:
                try:
                    u32.UnhookWindowsHookEx(hm)
                except Exception:
                    pass
            if hk:
                try:
                    u32.UnhookWindowsHookEx(hk)
                except Exception:
                    pass
            _ = (m_proc, k_proc)

    def _detect_polling_user_input(self, now: float) -> str:
        """20ms 轮询检测人类物理输入（Esc / 光标位移 / 鼠标按键 / GetLastInputInfo 步进）。"""
        # 1. Esc 键最高优先级
        if not self._self_esc_held and (now - self._self_esc_released_at) > 0.08:
            if self._is_vk_down(_VK_ESCAPE):
                return "physical_key_esc"

        if self._in_flight_synthetic > 0:
            return ""

        # 2. 光标位移检测（过滤掉自身刚发出的合成移动落地）
        cur_pos = self._read_cursor()
        cursor_moved = False
        if cur_pos is not None:
            if self._last_known_cursor is None:
                self._last_known_cursor = cur_pos
            else:
                dx = abs(cur_pos[0] - self._last_known_cursor[0])
                dy = abs(cur_pos[1] - self._last_known_cursor[1])
                if dx > self._cursor_delta_px or dy > self._cursor_delta_px:
                    exp = self._expected_cursor
                    if (
                        exp is not None
                        and (now - self._mouse_sent_mono) <= 0.10
                        and abs(cur_pos[0] - exp[0]) <= self._cursor_delta_px
                        and abs(cur_pos[1] - exp[1]) <= self._cursor_delta_px
                    ):
                        self._last_known_cursor = cur_pos
                    else:
                        cursor_moved = True
                        return "physical_mouse_move"

        # 3. 鼠标物理按键按下
        if self._has_user_mouse_button_down(now):
            return "physical_mouse_click"

        # 4. GetLastInputInfo 时间戳推进（屏蔽自身合成输入窗口内的单次刷新）
        cur_tick = self._read_last_input_tick()
        if cur_tick is not None:
            if self._last_known_tick is None:
                self._last_known_tick = cur_tick
            elif cur_tick != self._last_known_tick:
                in_self_window = (
                    not self._synthetic_tick_consumed
                    and (now - self._last_synthetic_mono) <= (self._self_tick_window_ms / 1000.0)
                )
                if in_self_window and self._last_synthetic_tick is not None:
                    fwd = _tick_diff_u32(cur_tick, self._last_synthetic_tick)
                    bwd = _tick_diff_u32(self._last_synthetic_tick, cur_tick)
                    in_self_window = (fwd <= self._self_tick_window_ms or bwd <= self._self_tick_window_ms)
                if in_self_window and not cursor_moved:
                    self._last_known_tick = cur_tick
                    self._synthetic_tick_consumed = True
                else:
                    self._last_known_tick = cur_tick
                    return "physical_key_press"
        return ""

    def _watchdog_poll_once(self) -> None:
        now = float(self._clock())
        self._watchdog_ticks += 1

        # 阶段 1：钩子存活监控（泵线程状态 + 心跳 + 合成回显）
        if self._hook_healthy:
            if self._pump_exit_reason == "hook_pump_error":
                self._degrade("hook_pump_error")
            elif self._watchdog_ticks >= 2 and self._hook_thread is not None and not self._hook_thread.is_alive():
                self._degrade(self._pump_exit_reason or "hook_pump_exited")

        if self._hook_healthy and self._hook_tid:
            if (now - self._last_heartbeat_sent_mono) >= self._heartbeat_interval_sec:
                self._heartbeat_seq += 1
                self._last_heartbeat_sent_mono = now
                try:
                    post_fn = getattr(self._user32, "PostThreadMessageW", None)
                    if post_fn is not None:
                        ok_post = post_fn(self._hook_tid, WM_BRAKE_HEARTBEAT, self._heartbeat_seq, 0)
                        if isinstance(ok_post, int) and not isinstance(ok_post, bool) and not ok_post:
                            self._degrade("hook_heartbeat_failed")
                except Exception:
                    self._degrade("hook_heartbeat_failed")
            if self._hook_healthy and (now - self._last_heartbeat_ack_mono) > self._heartbeat_timeout_sec:
                self._degrade("hook_heartbeat_timeout")

        if self._hook_healthy:
            if self._mouse_pending_echo_since > 0.0:
                if self._mouse_echo_box[0] > self._mouse_echo_baseline:
                    self._mouse_pending_echo_since = 0.0
                elif (now - self._mouse_pending_echo_since) > self._echo_timeout_sec:
                    self._mouse_pending_echo_since = 0.0
                    self._degrade("hook_echo_lost")
            if self._kb_pending_echo_since > 0.0:
                if self._kb_echo_box[0] > self._kb_echo_baseline:
                    self._kb_pending_echo_since = 0.0
                elif (now - self._kb_pending_echo_since) > self._echo_timeout_sec:
                    self._kb_pending_echo_since = 0.0
                    self._degrade("hook_echo_lost")

        # 阶段 2：20ms 高频轮询检测（降级后作为主刹车；钩子健康态下作为静默摘钩交叉复核）
        ext_seen_now = self._mouse_ext_box[0] + self._kb_ext_box[0]
        polled_reason = self._detect_polling_user_input(now)
        if polled_reason and not self._aborted_flag[0]:
            if not self._hook_healthy:
                self._trigger_abort(polled_reason, BRAKE_MODE_FALLBACK_POLLING)
                return
            # 钩子名义健康却未在 1 个轮询周期内触发中断 -> 判定 OS 静默摘钩，立刻降级并中止
            if not self._pending_unhook_reason:
                self._pending_unhook_reason = polled_reason
                self._pending_unhook_since = now
                self._pending_unhook_ext_count = ext_seen_now
            elif (now - self._pending_unhook_since) >= self._poll_interval_sec * 0.8:
                if ext_seen_now > self._pending_unhook_ext_count:
                    self._pending_unhook_reason = ""
                else:
                    self._degrade("hook_silent_unhook")
                    self._trigger_abort(polled_reason, BRAKE_MODE_FALLBACK_POLLING)
                    return
        elif self._pending_unhook_reason and not self._aborted_flag[0]:
            # 若先前的瞬态 Tick 变化已被捕获（如用户松手后），只要钩子未收到任何外部事件，即确认静默摘钩并中止
            if ext_seen_now > self._pending_unhook_ext_count:
                self._pending_unhook_reason = ""
            elif (now - self._pending_unhook_since) >= self._poll_interval_sec * 0.8:
                reason = self._pending_unhook_reason
                self._pending_unhook_reason = ""
                self._degrade("hook_silent_unhook")
                self._trigger_abort(reason, BRAKE_MODE_FALLBACK_POLLING)

    def _watchdog_loop(self) -> None:
        while not self._stop_ev.is_set():
            if self._aborted_flag[0]:
                break
            try:
                self._watchdog_poll_once()
            except Exception:
                pass
            if self._aborted_flag[0]:
                break
            self._stop_ev.wait(self._poll_interval_sec)

    def start(self, *, ready_timeout_sec: float = 0.5) -> dict:
        self._started_at = float(self._clock())
        self._last_heartbeat_ack_mono = self._started_at
        self._last_heartbeat_sent_mono = self._started_at
        self._last_known_cursor = self._read_cursor()
        self._last_known_tick = self._read_last_input_tick()

        if self._enable_hooks and self._user32 is not None and self._kernel32 is not None:
            self._hook_thread = threading.Thread(
                target=self._hook_pump_loop,
                name="modot-brake-hook",
                daemon=True,
            )
            self._hook_thread.start()
            if not self._hook_ready.wait(max(0.05, float(ready_timeout_sec))):
                self._degrade("hook_init_timeout")
            elif not self._hooks_installed:
                self._degrade("hook_install_failed")
        else:
            self._degrade("hooks_unavailable")

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name="modot-brake-watchdog",
            daemon=True,
        )
        self._watchdog_thread.start()
        return self.status()

    def stop(self, *, join_timeout_sec: float = 0.5) -> dict:
        self._stop_ev.set()
        if self._hook_tid and self._user32 is not None:
            try:
                self._user32.PostThreadMessageW(self._hook_tid, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._watchdog_thread is not None and self._watchdog_thread is not threading.current_thread():
            self._watchdog_thread.join(timeout=max(0.05, float(join_timeout_sec)))
        if self._hook_thread is not None and self._hook_thread is not threading.current_thread():
            self._hook_thread.join(timeout=max(0.05, float(join_timeout_sec)))
        return self.status()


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
        self._last_brake_status: dict = {
            "brakeMode": BRAKE_MODE_HOOK,
            "hookHealthy": True,
            "degradedReason": "",
            "brakeDegradedWarning": "",
        }

    def record_brake_status(self, status: dict | None) -> None:
        if not isinstance(status, dict):
            return
        self._last_brake_status = {
            "brakeMode": str(status.get("brakeMode") or BRAKE_MODE_HOOK),
            "hookHealthy": bool(status.get("hookHealthy", True)),
            "degradedReason": str(status.get("degradedReason") or ""),
            "brakeDegradedWarning": str(status.get("brakeDegradedWarning") or ""),
        }

    def brake_status(self) -> dict:
        return dict(self._last_brake_status)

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
