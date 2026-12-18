#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Windows 桌面独立执行助手（子进程）——把原生 COM UIA、单窗抓图和真键鼠输入与主服务彻底隔离。

为什么必须放在独立子进程里：
    1. 目标 Windows 应用的 UI 线程随时可能卡死；把 UIA COM 放在子进程里，
       用户点「停止」时宿主可在几十毫秒内强杀助手，绝不拖垮 Modot 聊天主进程。
    2. 子进程启动第一步就声明 `PerMonitorV2` DPI 感知，确保 125%/150%/200% 缩放屏下坐标 0 像素漂移。
    3. 遇到管理员权限窗口且用户主动同意 UAC 提权时，可用同一个脚本走 `--loopback-server`
       以高权限短生命周期运行，任务结束立刻退出，无需让整个 Modot 常驻管理员权限。

依赖策略：
    100% 仅用 Python 标准库 + Windows 系统自带 DLL（UIAutomationCore / user32 / gdi32 / ole32 / oleaut32），
    兼容 Windows 10/11 家庭版与专业版，零第三方安装包依赖。
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import sys
import threading
import time
import uuid
import zlib

try:
    from . import desktop_ocr as _OCR
except ImportError:
    import desktop_ocr as _OCR
try:
    from . import desktop_coop as _COOP
except ImportError:
    import desktop_coop as _COOP
try:
    from . import desktop_cursor as _CURSOR
except ImportError:
    import desktop_cursor as _CURSOR

_VISUAL_ONLY_NOTICE = (
    "画面与 OCR 仅反映当前窗口的可见表面文字；标有 [贴边可能截断] 的行紧贴窗口边缘可能缺失前后字，请明确标注不完整而不要自行补全；"
    "表情包、图片、直播卡片、短视频和文件压缩包若未实际点开查看，只能说明它们出现在画面中，不能当作已读取内容。"
)


IS_WINDOWS = sys.platform == "win32"

# ─────────────────────────── Windows 常量与结构体 ───────────────────────────

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
GW_HWNDPREV = 3
GW_OWNER = 4
GWL_STYLE = -16
ES_READONLY = 0x0800
WM_SETTEXT = 0x000C
EM_GETTEXTMODE = 0x0400 + 90
TM_RICHTEXT = 2
BM_SETSTATE = 0x00F3
WM_KEYUP = 0x0101
VK_SPACE = 0x20
BS_TYPEMASK = 0x000F
BS_PUSHBUTTON, BS_DEFPUSHBUTTON = 0, 1
BS_CHECKBOX, BS_AUTOCHECKBOX, BS_RADIOBUTTON = 2, 3, 4
BS_3STATE, BS_AUTO3STATE, BS_AUTORADIOBUTTON = 5, 6, 9
_BUTTON_STYLES = {
    "invoke": (BS_PUSHBUTTON, BS_DEFPUSHBUTTON),
    "toggle": (BS_CHECKBOX, BS_AUTOCHECKBOX, BS_3STATE, BS_AUTO3STATE),
    "select": (BS_RADIOBUTTON, BS_AUTORADIOBUTTON),
}
WM_GETOBJECT = 0x003D
OBJID_CLIENT = -4
SMTO_ABORTIFHUNG = 0x0002
GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002
PW_RENDERFULLCONTENT = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20

# UIA Pattern IDs（来自 Windows SDK UIAutomationClient.h）
UIA_INVOKE_PATTERN_ID = 10000
UIA_VALUE_PATTERN_ID = 10002
UIA_SCROLL_PATTERN_ID = 10004
UIA_EXPAND_COLLAPSE_PATTERN_ID = 10005
UIA_SELECTION_ITEM_PATTERN_ID = 10010
UIA_TOGGLE_PATTERN_ID = 10015

# UIA ControlType IDs -> 人类可读角色名
UIA_CONTROL_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox",
    50004: "Edit", 50005: "Hyperlink", 50006: "Image", 50007: "ListItem",
    50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar", 50015: "Slider",
    50016: "Spinner", 50017: "StatusBar", 50018: "Tab", 50019: "TabItem",
    50020: "Text", 50021: "ToolBar", 50022: "ToolTip", 50023: "Tree",
    50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb",
    50028: "DataGrid", 50029: "DataItem", 50030: "Document", 50031: "SplitButton",
    50032: "Window", 50033: "Pane", 50034: "Header", 50035: "HeaderItem",
    50036: "Table", 50037: "TitleBar", 50038: "Separator",
}

# SendInput 常量
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_RBUTTONDOWN = 0x0204
WM_MBUTTONDOWN = 0x0207
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104

VK_MAP = {
    "backspace": 0x08, "tab": 0x09, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12,
    "pause": 0x13, "capslock": 0x14, "esc": 0x1B, "escape": 0x1B,
    "space": 0x20, "pageup": 0x21, "pagedown": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "delete": 0x2E, "del": 0x2E, "win": 0x5B, "meta": 0x5B,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    **{chr(c).lower(): c for c in range(ord("A"), ord("Z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
}


if IS_WINDOWS:
    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    def _guid(text: str) -> GUID:
        return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)

    CLSID_CUIAutomation8 = _guid("E22AD333-B25F-460C-83D0-0581107395C9")
    IID_IUIAutomation2 = _guid("34723AFF-0C9D-49D0-9896-7AB52DF8CD8A")
    IID_INVOKE = _guid("FB377FBE-8EA6-46D5-9C73-6499642D3059")
    IID_SELECTION_ITEM = _guid("A8EFA66A-0FDA-421A-9194-38021F3578EA")
    IID_VALUE = _guid("A94CD8B1-0844-4CD6-9D2D-640537AB39E9")
    IID_TOGGLE = _guid("94CF8058-9B8D-4AB9-8BFD-4CD0A33C8C70")
    IID_EXPAND_COLLAPSE = _guid("619BE086-1F4E-4EE4-BAFA-210128738730")
    IID_SCROLL = _guid("88F4D42A-E881-459D-A77C-73BBBB7E02DC")

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
            ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
            ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG), ("biYPelsPerMeter", wt.LONG),
            ("biClrUsed", wt.DWORD), ("biClrImportant", wt.DWORD),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
            ("dwFlags", wt.DWORD), ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
            ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _fields_ = [("type", wt.DWORD), ("u", _INPUT_UNION)]

    class MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
            ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
            ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t),
        ]

    class TOKEN_ELEVATION(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wt.DWORD)]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    _advapi32 = ctypes.windll.advapi32
    _ole32 = ctypes.windll.ole32
    _oleaut32 = ctypes.windll.oleaut32
    _dwmapi = ctypes.windll.dwmapi

    # 声明 64 位指针返回/参数签名，防止句柄截断
    _user32.GetForegroundWindow.restype = wt.HWND
    _user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
    _user32.GetWindow.restype = wt.HWND
    _user32.IsWindow.argtypes = [wt.HWND]
    _user32.IsWindow.restype = wt.BOOL
    _user32.IsChild.argtypes = [wt.HWND, wt.HWND]
    _user32.IsWindowEnabled.argtypes = [wt.HWND]
    _user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    _user32.SendMessageW.restype = ctypes.c_ssize_t
    _user32.IsWindowVisible.argtypes = [wt.HWND]
    _user32.IsWindowVisible.restype = wt.BOOL
    _user32.IsIconic.argtypes = [wt.HWND]
    _user32.IsIconic.restype = wt.BOOL
    _user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _user32.GetWindowRect.restype = wt.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    _user32.GetDC.argtypes = [wt.HWND]
    _user32.GetDC.restype = wt.HDC
    _user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    _user32.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    _user32.PrintWindow.restype = wt.BOOL
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
    _user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    _user32.SetCursorPos.restype = wt.BOOL
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short
    _user32.SendInput.argtypes = [wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    _user32.SendInput.restype = wt.UINT
    _user32.SetWindowsHookExW.restype = wt.HHOOK
    _user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    _user32.CallNextHookEx.restype = ctypes.c_ssize_t
    _user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    _gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
    _gdi32.CreateCompatibleDC.restype = wt.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wt.HBITMAP
    _gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
    _gdi32.SelectObject.restype = wt.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.DeleteDC.argtypes = [wt.HDC]
    _gdi32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _kernel32.OpenProcess.restype = wt.HANDLE
    _kernel32.CloseHandle.argtypes = [wt.HANDLE]
    _kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    _kernel32.GetCurrentProcess.restype = wt.HANDLE
    _advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
    _advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
    _oleaut32.SysAllocString.argtypes = [wt.LPCWSTR]
    _oleaut32.SysAllocString.restype = ctypes.c_void_p
    _oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
    _oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, wt.UINT, ctypes.POINTER(wt.LONG)]
    _oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, wt.UINT, ctypes.POINTER(wt.LONG)]
    _oleaut32.SafeArrayGetElement.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LONG), ctypes.c_void_p]
    _oleaut32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
    _user32.SendMessageTimeoutW.argtypes = [
        wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t),
    ]
    _user32.SendMessageTimeoutW.restype = wt.LPARAM
    _user32.WindowFromPoint.argtypes = [wt.POINT]
    _user32.WindowFromPoint.restype = wt.HWND
    _user32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    _user32.GetAncestor.restype = wt.HWND
    _user32.SetWindowDisplayAffinity.argtypes = [wt.HWND, wt.DWORD]
    _user32.SetWindowDisplayAffinity.restype = wt.BOOL
    if hasattr(_user32, "SetProcessDpiAwarenessContext"):
        _user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        _user32.SetProcessDpiAwarenessContext.restype = wt.BOOL


# ─────────────────────────── COM 虚表调用辅助 ───────────────────────────

def _vtbl_call(ptr: int, slot: int, restype, argtypes, *args):
    """按 Windows SDK 确认过的 COM 虚表槽位直接调用原生接口方法。"""
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, ctypes.POINTER(ctypes.c_void_p))[slot]
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)
    return fn(ptr, *args)


def _com_release(ptr) -> None:
    val = ptr.value if isinstance(ptr, ctypes.c_void_p) else int(ptr or 0)
    if val:
        try:
            _vtbl_call(val, 2, wt.ULONG, [])
        except Exception:
            pass


def _bstr_to_str(bstr_ptr: int) -> str:
    if not bstr_ptr:
        return ""
    try:
        return ctypes.wstring_at(bstr_ptr)
    finally:
        _oleaut32.SysFreeString(bstr_ptr)


def _encode_bgra_to_png(bgra: bytes, width: int, height: int) -> bytes:
    """将 BGRA 像素缓冲无损编码为标准 PNG（优先走 Pillow，缺包时退回纯标准库 zlib 编码）。"""
    try:
        from PIL import Image
        import io
        img = Image.frombuffer("RGBA", (width, height), bgra, "raw", "BGRA", 0, 1)
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()
    except Exception:
        pass
    # 纯标准库 PNG 编码：把每行 BGRA 转 RGB 并拼过滤字节 0
    row_stride = width * 4
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)
        off = y * row_stride
        row = bgra[off:off + row_stride]
        rgb = bytearray(width * 3)
        rgb[0::3] = row[2::4]  # R
        rgb[1::3] = row[1::4]  # G
        rgb[2::3] = row[0::4]  # B
        raw_rows.extend(rgb)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw_rows), 6)) + _chunk(b"IEND", b"")


# ─────────────────────────── 进程提权与窗口信息 ───────────────────────────

def _is_process_elevated(pid: int | None = None) -> bool | None:
    """检测指定 PID（或当前进程）是否运行在高完整性管理员权限。"""
    if not IS_WINDOWS:
        return False
    hproc = None
    close_proc = False
    try:
        if pid is None:
            hproc = _kernel32.GetCurrentProcess()
        else:
            hproc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            close_proc = True
            if not hproc:
                # 无法 OpenProcess(QUERY_LIMITED) 往往意味着 PPL/高权限系统进程
                return True
        htok = wt.HANDLE()
        if not _advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htok)):
            return True if pid is not None else False
        try:
            elev = TOKEN_ELEVATION()
            ret_len = wt.DWORD()
            ok = _advapi32.GetTokenInformation(
                htok, TOKEN_ELEVATION_CLASS, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len)
            )
            return bool(elev.TokenIsElevated) if ok else None
        finally:
            _kernel32.CloseHandle(htok)
    except Exception:
        return None
    finally:
        if close_proc and hproc:
            _kernel32.CloseHandle(hproc)


def _process_image_path(pid: int) -> str:
    if not IS_WINDOWS:
        return ""
    hproc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(hproc)


def _window_title(hwnd: int) -> str:
    n = _user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 2)
    _user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def _window_class(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    _user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value


def _native_control(window: int, element: int) -> tuple[int, str]:
    """返回本次定位到的原生控件句柄和类名。网页等虚拟控件没有独立子窗口。"""
    handle = wt.HWND()
    # IUIAutomationElement::get_CurrentNativeWindowHandle
    hr = _vtbl_call(element, 36, ctypes.c_long, [ctypes.POINTER(wt.HWND)], ctypes.byref(handle))
    if hr != 0 or not handle.value:
        return 0, ""
    child = handle.value
    if child != window and not _user32.IsChild(window, child):
        return 0, ""
    return child, _window_class(child).casefold()


def _verify_rich_edit(control: int, actual: str, expected: str) -> tuple[str, bool]:
    """RichEdit 用 CR 表示换行，富文本模式还会在正文外附加一个段落结束符。"""
    if actual.endswith("\r") and _user32.SendMessageW(control, EM_GETTEXTMODE, 0, 0) & TM_RICHTEXT:
        actual = actual.removesuffix("\r")
    # 先去系统标记再核对，否则单行框丢掉的末尾回车恰好会被标记补上。
    return actual, actual == expected.replace("\r\n", "\r").replace("\n", "\r")


def _read_back_value(pattern: int, expected: str, *, chromium: bool) -> str | None:
    """Chromium 先接受填写，稍后才更新辅助功能树。只重读原控件，不重发填写。"""
    deadline = time.monotonic() + (1.0 if chromium else 0)
    while True:
        vb = ctypes.c_void_p()
        hr = _vtbl_call(pattern, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vb))
        if hr != 0:
            return None
        actual = _bstr_to_str(vb.value)
        if actual == expected or time.monotonic() >= deadline:
            return actual
        time.sleep(0.02)


def _window_rect(hwnd: int) -> list[int]:
    rc = wt.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rc)):
        return [0, 0, 0, 0]
    return [int(rc.left), int(rc.top), max(0, int(rc.right - rc.left)), max(0, int(rc.bottom - rc.top))]


def _window_is_cloaked(hwnd: int) -> bool:
    val = wt.DWORD(0)
    hr = _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val))
    return hr == 0 and bool(val.value)


def _window_state(hwnd: int, fg_hwnd: int) -> str:
    if not _user32.IsWindow(hwnd):
        return "closed"
    if _user32.IsIconic(hwnd):
        return "minimized"
    if _window_is_cloaked(hwnd):
        return "occluded"
    return "visible" if hwnd == fg_hwnd else "visible_background"


def _has_unsaved_hint(title: str) -> bool:
    t = title or ""
    return ("*" in t) or ("●" in t) or ("未保存" in t) or ("unsaved" in t.lower())


_EXTERNAL_BROWSER_EXES = {"chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "vivaldi.exe", "firefox.exe", "arc.exe"}
_CHROMIUM_CLASSES = {"Chrome_WidgetWin_1", "Chrome_WidgetWin_0"}


def _is_external_browser(class_name: str, app_name: str) -> bool:
    app_l = (app_name or "").lower()
    if app_l in _EXTERNAL_BROWSER_EXES:
        return True
    return False


def _is_chromium_window(class_name: str, app_name: str) -> bool:
    if class_name in _CHROMIUM_CLASSES:
        return True
    return (app_name or "").lower() in {"chrome.exe", "msedge.exe", "brave.exe", "opera.exe", "vivaldi.exe", "arc.exe"}


def _find_chromium_render_hwnd(parent_hwnd: int) -> int:
    """查找 Chromium/Edge 窗口内的 `Chrome_RenderWidgetHostHWND` 渲染子窗，便于直达网页 Document 子树。"""
    if not IS_WINDOWS or not parent_hwnd:
        return 0
    found = [0]
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(child, _lp):
        cls = _window_class(int(child))
        if cls == "Chrome_RenderWidgetHostHWND":
            found[0] = int(child)
            return False
        return True

    try:
        _user32.EnumChildWindows(parent_hwnd, WNDENUMPROC(_cb), 0)
    except Exception:
        pass
    return found[0]


def _wake_chromium_uia(hwnd: int, render_hwnd: int = 0) -> None:
    """向 Chromium 渲染窗轻触发一次 WM_GETOBJECT(OBJID_CLIENT)，唤醒延迟构建的网页 UIA 树（不切焦点）。"""
    if not IS_WINDOWS:
        return
    res = ctypes.c_size_t(0)
    for target in (render_hwnd, hwnd):
        if target:
            try:
                _user32.SendMessageTimeoutW(
                    target, WM_GETOBJECT, 0, OBJID_CLIENT, SMTO_ABORTIFHUNG, 250, ctypes.byref(res),
                )
            except Exception:
                pass


def _window_visible_frame(hwnd: int) -> tuple[int, int, int, int]:
    """返回窗口在 DWM 下的真实可见边框 (left, top, right, bottom)，既排除透明阴影又不漏真实标题条。"""
    if IS_WINDOWS and _dwmapi is not None:
        try:
            rc = wt.RECT()
            hr = _dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rc), ctypes.sizeof(rc))
            if hr == 0 and rc.right > rc.left and rc.bottom > rc.top:
                return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        except Exception:
            pass
    wr = _window_rect(hwnd)
    return (wr[0], wr[1], wr[0] + wr[2], wr[1] + wr[3])


def _find_occluding_window_in_zorder(hwnd: int, abs_x: int, abs_y: int) -> int:
    """沿 Z 序向上核查位于 hwnd 之上的真实可见顶层窗口，防止 Electron/自绘窗上沿边框绕过单点 WindowFromPoint。"""
    if not IS_WINDOWS or not hwnd:
        return 0
    try:
        cur_raw = _user32.GetWindow(int(hwnd), GW_HWNDPREV)
    except Exception:
        return 0
    if not isinstance(cur_raw, int) or cur_raw <= 0:
        return 0
    cur = cur_raw
    visited = 0
    while cur and visited < 64:
        visited += 1
        if cur != int(hwnd):
            try:
                vis = _user32.IsWindowVisible(cur)
                iconic = _user32.IsIconic(cur)
                if isinstance(vis, int) and vis and not (isinstance(iconic, int) and iconic):
                    ex = _user32.GetWindowLongW(cur, GWL_EXSTYLE)
                    if not (isinstance(ex, int) and (ex & WS_EX_TRANSPARENT)):
                        cls = _window_class(cur)
                        if not (cls.startswith("ModotCoopHud_") or cls.startswith("ModotSimFocusOverlay_")):
                            if not _window_is_cloaked(cur):
                                fl, ft, fr, fb = _window_visible_frame(cur)
                                if (fr - fl) > 4 and (fb - ft) > 4:
                                    if (fl - 2) <= abs_x <= (fr + 2) and (ft - 2) <= abs_y <= (fb + 2):
                                        return int(cur)
            except Exception:
                pass
        try:
            nxt_raw = _user32.GetWindow(cur, GW_HWNDPREV)
        except Exception:
            break
        if not isinstance(nxt_raw, int) or nxt_raw <= 0 or nxt_raw == cur:
            break
        cur = nxt_raw
    return 0


def _choose_ocr_scale(orig_w: int, orig_h: int, *, is_region: bool = False) -> float:
    """按裁剪/窗口尺寸选择本地 OCR 放大倍率：小字窄列（如 QQ/微信会话列表）自动 2.6-2.8x 叠加对比度锐化。"""
    w = int(orig_w or 0)
    h = int(orig_h or 0)
    dim = max(w, h)
    small_side = min(w, h) if (w > 0 and h > 0) else dim
    if is_region and dim > 0 and (small_side < 420 or dim < 750):
        return 2.8
    if is_region or (dim > 0 and dim < 1200):
        return 2.0
    return 1.8


def _point_belongs_to_hwnd(hwnd: int, px: int, py: int) -> bool:
    h_at = int(_user32.WindowFromPoint(wt.POINT(int(px), int(py))) or 0)
    if not h_at:
        return False
    root_at = int(_user32.GetAncestor(h_at, GA_ROOT) or h_at)
    return h_at == hwnd or root_at == hwnd


def _is_rect_visible_for_hwnd(
    hwnd: int,
    rect: tuple[int, int, int, int],
    *,
    pointer_pt: tuple[int, int] | None = None,
) -> bool:
    """严格采样落点中心与矩形四个内缩角：只要指针落点或控件关键区域被其他前台窗盖住即判遮挡，绝不画到前台应用上。"""
    if not IS_WINDOWS or not hwnd or not _user32.IsWindow(hwnd) or _user32.IsIconic(hwnd):
        return False
    x, y, w, h = rect
    if w <= 2 or h <= 2:
        return False
    if pointer_pt is not None and not _point_belongs_to_hwnd(hwnd, int(pointer_pt[0]), int(pointer_pt[1])):
        return False
    cx, cy = x + w // 2, y + h // 2
    if not _point_belongs_to_hwnd(hwnd, cx, cy):
        return False
    dx = min(10, max(2, w // 6))
    dy = min(10, max(2, h // 6))
    corners = (
        (x + dx, y + dy),
        (x + w - dx, y + dy),
        (x + dx, y + h - dy),
        (x + w - dx, y + h - dy),
    )
    return all(_point_belongs_to_hwnd(hwnd, px, py) for px, py in corners)


if IS_WINDOWS:
    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wt.UINT),
            ("lpfnWndProc", ctypes.c_void_p),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wt.HINSTANCE),
            ("hIcon", wt.HICON),
            ("hCursor", wt.HANDLE),
            ("hbrBackground", wt.HBRUSH),
            ("lpszMenuName", wt.LPCWSTR),
            ("lpszClassName", wt.LPCWSTR),
        ]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wt.HDC),
            ("fErase", wt.BOOL),
            ("rcPaint", wt.RECT),
            ("fRestore", wt.BOOL),
            ("fIncUpdate", wt.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wt.DWORD),
            ("rcMonitor", wt.RECT),
            ("rcWork", wt.RECT),
            ("dwFlags", wt.DWORD),
        ]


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


_EMPTY_CONTAINER_ROLES = frozenset({"Pane", "Group", "Custom"})
_ROOT_CONTROL_ROLES = frozenset({"Window", "Document"})


def _dedupe_and_prune_controls(
    controls: list[dict],
    window_rect: list[int] | tuple[int, int, int, int] | None = None,
    *,
    max_nodes: int = 160,
) -> tuple[list[dict], int]:
    """清理重复、零面积、完全越界与无语义空壳 UIA 控件，并重排连续 elementId。"""
    if not controls:
        return [], 0
    limit = max(1, int(max_nodes or 160))
    has_wr = bool(
        isinstance(window_rect, (list, tuple))
        and len(window_rect) == 4
        and int(window_rect[2]) > 0
        and int(window_rect[3]) > 0
    )
    wx0 = int(window_rect[0]) - 8 if has_wr else 0
    wy0 = int(window_rect[1]) - 8 if has_wr else 0
    wx1 = int(window_rect[0]) + int(window_rect[2]) + 8 if has_wr else 0
    wy1 = int(window_rect[1]) + int(window_rect[3]) + 8 if has_wr else 0

    kept: list[dict] = []
    seen_rid: dict[tuple[int, ...], int] = {}
    seen_sig: dict[tuple, int] = {}
    pruned = 0

    for raw in controls:
        if not isinstance(raw, dict):
            pruned += 1
            continue
        role = str(raw.get("role") or "")
        name = str(raw.get("name") or "").strip()
        aid = str(raw.get("aid") or "").strip()
        val = str(raw.get("value") or "").strip()
        patterns = list(raw.get("patterns") or [])
        bounds = raw.get("bounds") if isinstance(raw.get("bounds"), (list, tuple)) and len(raw.get("bounds")) == 4 else [0, 0, 0, 0]
        bx, by, bw, bh = int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
        is_root = role in _ROOT_CONTROL_ROLES

        if not is_root and (bw <= 0 or bh <= 0):
            pruned += 1
            continue
        if not is_root and has_wr:
            if (bx + bw) <= wx0 or bx >= wx1 or (by + bh) <= wy0 or by >= wy1:
                pruned += 1
                continue
        if role in _EMPTY_CONTAINER_ROLES and not name and not val and not patterns:
            pruned += 1
            continue

        rid_raw = raw.get("runtimeId")
        rid = tuple(int(v) for v in rid_raw) if isinstance(rid_raw, (list, tuple)) and rid_raw else ()
        sig = (role, name, aid, val, (bx, by, bw, bh))

        dup_idx = seen_rid.get(rid) if rid else None
        if dup_idx is None:
            dup_idx = seen_sig.get(sig)
        if dup_idx is not None:
            # 若后者携带更多交互 pattern，原地保留信息更丰富的那条
            prev_patterns = kept[dup_idx].get("patterns") or []
            if len(patterns) > len(prev_patterns):
                kept[dup_idx] = dict(raw, bounds=[bx, by, bw, bh])
            pruned += 1
            continue

        idx = len(kept)
        kept.append(dict(raw, bounds=[bx, by, bw, bh]))
        if rid:
            seen_rid[rid] = idx
        seen_sig[sig] = idx

    # 二次折叠：若无名无值的容器壳（Group/Pane/Custom）与某个命名/真实交互控件几乎同框（±2px），裁掉外层空壳
    named_boxes: list[tuple[int, int, int, int]] = []
    for item in kept:
        r = str(item.get("role") or "")
        n = str(item.get("name") or "").strip()
        v = str(item.get("value") or "").strip()
        if (n or v) and r not in _ROOT_CONTROL_ROLES:
            b = item["bounds"]
            named_boxes.append((b[0], b[1], b[2], b[3]))
    if named_boxes:
        collapsed: list[dict] = []
        for item in kept:
            r = str(item.get("role") or "")
            n = str(item.get("name") or "").strip()
            v = str(item.get("value") or "").strip()
            if r in _EMPTY_CONTAINER_ROLES and not n and not v:
                bx, by, bw, bh = item["bounds"]
                if any(
                    abs(bx - nx) <= 2 and abs(by - ny) <= 2 and abs(bw - nw) <= 4 and abs(bh - nh) <= 4
                    for nx, ny, nw, nh in named_boxes
                ):
                    pruned += 1
                    continue
            collapsed.append(item)
        kept = collapsed

    if len(kept) > limit:
        pruned += len(kept) - limit
        kept = kept[:limit]

    for idx, item in enumerate(kept):
        item["elementId"] = f"el_{idx}"
    return kept, pruned


# ─────────────────────────── 核心执行器 ───────────────────────────

class DesktopHelperEngine:
    """运行在独立子进程内的原生 COM UIA + 单窗抓图 + 真键鼠物理刹车执行引擎。"""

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

    # -------- 1. 窗口枚举 --------
    def list_windows(self, query: str = "", include_minimized: bool = True) -> dict:
        if not IS_WINDOWS:
            return dict(ok=True, selfElevated=False, targets=[])
        fg = int(_user32.GetForegroundWindow() or 0)
        q = (query or "").strip().lower()
        found = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _cb(hwnd, _lp):
            h = int(hwnd)
            if not _user32.IsWindowVisible(h):
                return True
            if _user32.GetWindow(h, GW_OWNER):
                return True
            ex = _user32.GetWindowLongW(h, GWL_EXSTYLE)
            if ex & WS_EX_TOOLWINDOW:
                return True
            if _window_is_cloaked(h):
                return True
            title = _window_title(h)
            if not title:
                return True
            minimized = bool(_user32.IsIconic(h))
            if minimized and not include_minimized:
                return True
            pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            exe = _process_image_path(int(pid.value))
            app_name = Path(exe).name if exe else _window_class(h)
            if q and (q not in title.lower()) and (q not in app_name.lower()):
                return True
            bounds = _window_rect(h)
            elev = _is_process_elevated(int(pid.value))
            cls_name = _window_class(h)
            ext_browser = _is_external_browser(cls_name, app_name)
            found.append(dict(
                targetId=f"win:{h:x}",
                hwnd=h,
                kind="window",
                backend="host_desktop",
                title=title,
                appName=app_name,
                className=cls_name,
                pid=int(pid.value),
                processExe=exe,
                bounds=dict(x=bounds[0], y=bounds[1], w=bounds[2], h=bounds[3]),
                state="minimized" if minimized else ("visible" if h == fg else "visible_background"),
                elevated=bool(elev),
                hasUnsavedHint=_has_unsaved_hint(title),
                canObserve=not minimized,
                canUiaControl=not minimized,
                isolatedInput=False,
                isExternalBrowser=ext_browser,
                **({"unavailableReason": "window_minimized"} if minimized else {}),
            ))
            return True

        _user32.EnumWindows(WNDENUMPROC(_cb), 0)
        # 标注同名歧义组，方便主模型或前端在多窗同名时做确认
        title_counts: dict[str, int] = {}
        for item in found:
            key = item["title"].strip().lower()
            title_counts[key] = title_counts.get(key, 0) + 1
        for item in found:
            key = item["title"].strip().lower()
            if title_counts[key] > 1:
                item["ambiguityGroup"] = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        return dict(ok=True, selfElevated=self._self_elevated, targets=found)

    # -------- 2. COM UIA 控件属性读取与树遍历 --------
    def _element_runtime_id(self, el_ptr: int) -> list[int]:
        sa = ctypes.c_void_p()
        hr = _vtbl_call(el_ptr, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(sa))
        if hr != 0 or not sa.value:
            return []
        try:
            lb, ub = wt.LONG(), wt.LONG()
            if _oleaut32.SafeArrayGetLBound(sa, 1, ctypes.byref(lb)) != 0:
                return []
            if _oleaut32.SafeArrayGetUBound(sa, 1, ctypes.byref(ub)) != 0:
                return []
            out = []
            for idx in range(lb.value, ub.value + 1):
                i_idx = wt.LONG(idx)
                val = ctypes.c_int(0)
                if _oleaut32.SafeArrayGetElement(sa, ctypes.byref(i_idx), ctypes.byref(val)) == 0:
                    out.append(int(val.value))
            return out
        finally:
            _oleaut32.SafeArrayDestroy(sa)

    def _element_info(self, el_ptr: int, eid: str, *, include_full_text: bool = False) -> dict | None:
        ct = ctypes.c_int(0)
        _vtbl_call(el_ptr, 21, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ct))
        role = UIA_CONTROL_TYPES.get(ct.value, f"Type_{ct.value}")

        name_b = ctypes.c_void_p()
        _vtbl_call(el_ptr, 23, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(name_b))
        raw_name = _bstr_to_str(name_b.value)

        aid_b = ctypes.c_void_p()
        _vtbl_call(el_ptr, 29, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(aid_b))
        aid = _bstr_to_str(aid_b.value)

        enabled = wt.BOOL(1)
        _vtbl_call(el_ptr, 28, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(enabled))

        offscreen = wt.BOOL(0)
        _vtbl_call(el_ptr, 38, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(offscreen))

        rc = wt.RECT()
        _vtbl_call(el_ptr, 43, ctypes.c_long, [ctypes.POINTER(wt.RECT)], ctypes.byref(rc))
        bounds = [int(rc.left), int(rc.top), max(0, int(rc.right - rc.left)), max(0, int(rc.bottom - rc.top))]

        patterns = []
        raw_value = None
        for pname, pid, piid in (
            ("Invoke", UIA_INVOKE_PATTERN_ID, IID_INVOKE),
            ("SelectionItem", UIA_SELECTION_ITEM_PATTERN_ID, IID_SELECTION_ITEM),
            ("Value", UIA_VALUE_PATTERN_ID, IID_VALUE),
            ("Toggle", UIA_TOGGLE_PATTERN_ID, IID_TOGGLE),
            ("ExpandCollapse", UIA_EXPAND_COLLAPSE_PATTERN_ID, IID_EXPAND_COLLAPSE),
            ("Scroll", UIA_SCROLL_PATTERN_ID, IID_SCROLL),
        ):
            p_ptr = ctypes.c_void_p()
            hr_p = _vtbl_call(
                el_ptr, 14, ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                pid, ctypes.byref(piid), ctypes.byref(p_ptr),
            )
            if hr_p == 0 and p_ptr.value:
                patterns.append(pname)
                if pname == "Value":
                    vb = ctypes.c_void_p()
                    if _vtbl_call(p_ptr.value, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vb)) == 0:
                        raw_v = _bstr_to_str(vb.value)
                        if raw_v:
                            raw_value = raw_v
                _com_release(p_ptr)

        if not (patterns or raw_name or aid or role in {"Custom", "DataItem", "Edit", "Document"}):
            return None

        rid = self._element_runtime_id(el_ptr)
        item = dict(
            elementId=eid,
            role=role,
            name=raw_name[:200],
            aid=aid[:120],
            enabled=bool(enabled.value),
            offscreen=bool(offscreen.value),
            patterns=patterns,
            bounds=bounds,
            runtimeId=rid,
        )
        if raw_value is not None:
            item["value"] = raw_value[:240]
        if include_full_text:
            # 控件摘要照旧压缩，但正文收集使用未经 200 字截断的原始文本，避免较长段落被静默裁断
            if raw_name:
                item["_fullName"] = raw_name
            if raw_value:
                item["_fullValue"] = raw_value
        return item

    def _walk_uia(
        self,
        root_ptr: int,
        max_nodes: int = 160,
        *,
        start_index: int = 0,
        source_hwnd: int = 0,
        skip_empty_containers: bool = False,
        visited_multiplier: int = 4,
        text_collector: list[str] | None = None,
        text_meta: dict | None = None,
        stop_at_document: bool = False,
        found_documents: list[int] | None = None,
        skip_offscreen_controls: bool = False,
    ) -> list[dict]:
        """广度优先遍历原生 COM ControlViewWalker，提取精简控件清单（支持网页 Document 子树独立预算与完整正文提取）。"""
        if not self._walker_ptr or not root_ptr:
            return []
        out: list[dict] = []
        queue: list[tuple[int, bool]] = [(root_ptr, False)]
        visited = 0
        max_visited = max(max_nodes * visited_multiplier, 240)
        seen_texts: set[str] = set()
        _CONTAINER_ROLES = {"Pane", "Group", "Custom", "Table", "List", "DataGrid", "Header"}
        _TEXT_ROLES = {"Text", "Hyperlink", "ListItem", "DataItem", "Document", "Button", "TabItem", "TreeItem", "Edit"}
        _SINGLE_NODE_TEXT_LIMIT = 12000
        try:
            while queue and len(out) < max_nodes and visited < max_visited:
                cur_ptr, owned = queue.pop(0)
                visited += 1
                descend = True
                try:
                    info = self._element_info(cur_ptr, f"el_{start_index + len(out)}", include_full_text=(text_collector is not None))
                    if info is not None:
                        full_name = str(info.pop("_fullName", "") or "")
                        full_val = str(info.pop("_fullValue", "") or "")
                        if source_hwnd:
                            info["sourceHwnd"] = source_hwnd
                        if info["role"] == "Document" and stop_at_document and visited > 1:
                            # 外层遍历遇到 Document 节点时停止向下钻取（避免与 Chrome_RenderWidgetHostHWND 重复收集）；
                            # 若尚未获取独立网页子树，则记下并留给专门的 Document 子树遍历（AddRef 保持存活）
                            if found_documents is not None:
                                _vtbl_call(cur_ptr, 1, wt.ULONG, [])
                                found_documents.append(cur_ptr)
                            descend = False
                        ib = info.get("bounds") or [0, 0, 0, 0]
                        is_hidden_node = bool(info.get("offscreen")) or (
                            skip_offscreen_controls
                            and info["role"] not in {"Window", "Document"}
                            and (ib[2] <= 0 or ib[3] <= 0)
                        )
                        if text_collector is not None and info["role"] in _TEXT_ROLES:
                            if is_hidden_node:
                                if (full_name.strip() or full_val.strip()) and text_meta is not None:
                                    text_meta["offscreenTextSkipped"] = True
                            else:
                                for raw_piece in (full_name.strip(), full_val.strip()):
                                    if not raw_piece or len(raw_piece) < 2:
                                        continue
                                    if len(raw_piece) > _SINGLE_NODE_TEXT_LIMIT:
                                        raw_piece = raw_piece[:_SINGLE_NODE_TEXT_LIMIT]
                                        if text_meta is not None:
                                            text_meta["singleNodeTruncated"] = True
                                    if raw_piece not in seen_texts:
                                        seen_texts.add(raw_piece)
                                        text_collector.append(raw_piece)
                        keep = True
                        if skip_empty_containers and info["role"] in _CONTAINER_ROLES and not info.get("patterns") and not str(info.get("name") or "").strip():
                            keep = False
                        if keep and skip_offscreen_controls and is_hidden_node and info["role"] not in {"Window", "Document"}:
                            keep = False
                        if keep:
                            out.append(info)
                    if descend:
                        child = ctypes.c_void_p()
                        hr_c = _vtbl_call(
                            self._walker_ptr, 4, ctypes.c_long,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                            cur_ptr, ctypes.byref(child),
                        )
                        if hr_c == 0 and child.value:
                            c_ptr = child.value
                            while c_ptr and len(queue) < max_visited:
                                queue.append((c_ptr, True))
                                nxt = ctypes.c_void_p()
                                hr_n = _vtbl_call(
                                    self._walker_ptr, 6, ctypes.c_long,
                                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                                    c_ptr, ctypes.byref(nxt),
                                )
                                c_ptr = nxt.value if (hr_n == 0 and nxt.value) else 0
                finally:
                    if owned:
                        _com_release(cur_ptr)
            if queue and text_meta is not None:
                text_meta["treeBudgetTruncated"] = True
        finally:
            for ptr, owned in queue:
                if owned:
                    _com_release(ptr)
        return out

    def _find_element_by_ref(self, root_ptr: int, *, runtime_id=None, aid="", name="", role="", max_visited: int = 3200) -> int:
        """在目标窗口子树内重新定位控件（优先按精确 runtimeId，次按 aid/name/role），返回 AddRef 后的 COM 指针。"""
        if not self._walker_ptr or not root_ptr:
            return 0
        want_rid = list(runtime_id) if isinstance(runtime_id, list) and runtime_id else None
        queue: list[tuple[int, bool]] = [(root_ptr, False)]
        fallback = 0
        visited = 0
        try:
            while queue and visited < max_visited:
                cur_ptr, owned = queue.pop(0)
                visited += 1
                matched = False
                if want_rid is not None:
                    if self._element_runtime_id(cur_ptr) == want_rid:
                        matched = True
                else:
                    a_b = ctypes.c_void_p()
                    _vtbl_call(cur_ptr, 29, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(a_b))
                    cur_aid = _bstr_to_str(a_b.value)
                    n_b = ctypes.c_void_p()
                    _vtbl_call(cur_ptr, 23, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(n_b))
                    cur_name = _bstr_to_str(n_b.value)
                    ct = ctypes.c_int(0)
                    _vtbl_call(cur_ptr, 21, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ct))
                    cur_role = UIA_CONTROL_TYPES.get(ct.value, "")
                    if aid and cur_aid == aid and (not role or cur_role == role):
                        matched = True
                    elif name and cur_name == name and (not role or cur_role == role):
                        if not aid:
                            matched = True
                        elif not fallback:
                            _vtbl_call(cur_ptr, 1, wt.ULONG, [])  # AddRef
                            fallback = cur_ptr
                if matched:
                    if not owned:
                        _vtbl_call(cur_ptr, 1, wt.ULONG, [])  # AddRef
                    if fallback:
                        _com_release(fallback)
                    return cur_ptr
                child = ctypes.c_void_p()
                if _vtbl_call(
                    self._walker_ptr, 4, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    cur_ptr, ctypes.byref(child),
                ) == 0 and child.value:
                    c_ptr = child.value
                    while c_ptr:
                        queue.append((c_ptr, True))
                        nxt = ctypes.c_void_p()
                        hr_n = _vtbl_call(
                            self._walker_ptr, 6, ctypes.c_long,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                            c_ptr, ctypes.byref(nxt),
                        )
                        c_ptr = nxt.value if (hr_n == 0 and nxt.value) else 0
                if owned:
                    _com_release(cur_ptr)
        finally:
            for ptr, owned in queue:
                if owned:
                    _com_release(ptr)
        return fallback

    # -------- 3. 单窗离线截屏（绝不抓主桌面整屏） --------
    def _capture_single_window_png(
        self,
        hwnd: int,
        crop_bounds: list[int] | None = None,
        *,
        zoom_scale: float | None = None,
        include_raw_png: bool = False,
    ) -> dict:
        if not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法获取实时画面")
        w_rect = _window_rect(hwnd)
        w, h = w_rect[2], w_rect[3]
        if w <= 0 or h <= 0:
            return dict(ok=False, errorCode="empty_window_size", error="目标窗口尺寸为空")

        hdc_win = _user32.GetDC(0)
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_win)
        hbmp = _gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old = _gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = bool(_user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
            if not ok:
                return dict(ok=False, errorCode="capture_failed", error="单窗画面捕获失败")
            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h  # top-down DIB
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0  # BI_RGB
            buf = (ctypes.c_ubyte * (w * h * 4))()
            rows = _gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, ctypes.byref(bmi), 0)
            if rows <= 0:
                return dict(ok=False, errorCode="capture_readback_failed", error="单窗像素读取失败")
            bgra = bytes(buf)
        finally:
            _gdi32.SelectObject(hdc_mem, old)
            _gdi32.DeleteObject(hbmp)
            _gdi32.DeleteDC(hdc_mem)
            _user32.ReleaseDC(0, hdc_win)

        # 如传了窗口内相对裁剪区域，严格钳制在单窗边界内
        out_w, out_h = w, h
        crop_x, crop_y = 0, 0
        if isinstance(crop_bounds, (list, tuple)) and len(crop_bounds) == 4:
            cx, cy, cw, ch = [int(v) for v in crop_bounds]
            x0 = max(0, min(w - 1, cx))
            y0 = max(0, min(h - 1, cy))
            x1 = max(x0 + 1, min(w, x0 + max(1, cw)))
            y1 = max(y0 + 1, min(h, y0 + max(1, ch)))
            crop_x, crop_y = x0, y0
            out_w, out_h = x1 - x0, y1 - y0
            cropped = bytearray(out_w * out_h * 4)
            src_stride = w * 4
            dst_stride = out_w * 4
            for row_i in range(out_h):
                s_off = (y0 + row_i) * src_stride + x0 * 4
                d_off = row_i * dst_stride
                cropped[d_off:d_off + dst_stride] = bgra[s_off:s_off + dst_stride]
            bgra = bytes(cropped)

        orig_png = _encode_bgra_to_png(bgra, out_w, out_h)
        frame_hash = _OCR.compute_frame_hash(orig_png)

        # 局部小字放大：仅当调用方显式指定 zoom_scale > 1 时放大返回图像（保持默认裁剪 1:1 像素尺寸不变）；
        # 本地 OCR 识别内部仍会对小区域自动 2x 放大并换算回 1:1 窗口坐标。
        eff_zoom = float(zoom_scale) if zoom_scale is not None else 1.0
        display_png = orig_png
        applied_scale = 1.0
        disp_w, disp_h = out_w, out_h
        if eff_zoom > 1.05:
            display_png, applied_scale, scaled_w, scaled_h = _OCR.upscale_png(orig_png, eff_zoom)
            if scaled_w > 0 and scaled_h > 0:
                disp_w, disp_h = scaled_w, scaled_h

        digest = hashlib.sha256(display_png).hexdigest()
        payload = dict(
            ok=True,
            width=disp_w,
            height=disp_h,
            origWidth=out_w,
            origHeight=out_h,
            appliedScale=round(applied_scale, 2),
            cropOrigin=[crop_x, crop_y],
            windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w, h=h),
            frameHash=frame_hash,
            bytes=len(display_png),
            hash=digest,
            mime="image/png",
            format="PNG",
            data_url="data:image/png;base64," + base64.b64encode(display_png).decode("ascii"),
        )
        if include_raw_png:
            payload["_orig_png"] = orig_png
        return payload

    def capture_monitor_frame(self, *, hwnd: int, max_width: int = 784) -> dict:
        """面向独立置顶悬浮小窗的低开销实时单窗采样（不走 UIA、不进模型上下文）。"""
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        fg = int(_user32.GetForegroundWindow() or 0)
        state = _window_state(hwnd, fg)
        if state in {"closed", "minimized"}:
            return dict(ok=False, errorCode=f"window_{state}", windowState=state, error="目标窗口已关闭或最小化")
        cap = self._capture_single_window_png(hwnd, None, zoom_scale=1.0, include_raw_png=True)
        if not cap.get("ok"):
            return cap
        orig_png = cap.pop("_orig_png", b"")
        mime = "image/png"
        encoded_bytes = orig_png
        out_w, out_h = cap["origWidth"], cap["origHeight"]
        try:
            from io import BytesIO
            from PIL import Image
            with Image.open(BytesIO(orig_png)) as img:
                if img.width > max_width:
                    nh = max(1, int(round(img.height * (max_width / img.width))))
                    img = img.resize((max_width, nh), Image.Resampling.BILINEAR)
                out_w, out_h = img.size
                buf = BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=80)
                encoded_bytes = buf.getvalue()
                mime = "image/jpeg"
        except Exception:
            pass
        return dict(
            ok=True,
            mime=mime,
            width=out_w,
            height=out_h,
            windowBounds=cap["windowBounds"],
            windowState=state,
            title=_window_title(hwnd),
            version=hashlib.sha1(encoded_bytes).hexdigest()[:12],
            dataUrl=f"data:{mime};base64," + base64.b64encode(encoded_bytes).decode("ascii"),
        )

    # -------- 4. 观测窗口 --------
    def observe_window(self, *, hwnd: int, capture: str = "none", crop_bounds=None,
                       element_id: str | None = None, max_nodes: int = 160,
                       text_offset: int = 0, max_text_chars: int = 6000,
                       ocr: str = "auto", zoom_scale: float | None = None) -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="桌面助手仅支持 Windows")
        t0 = time.monotonic()
        if not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        fg = int(_user32.GetForegroundWindow() or 0)
        state = _window_state(hwnd, fg)
        pid = wt.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        elevated = bool(_is_process_elevated(int(pid.value)))
        title = _window_title(hwnd)
        w_rect = _window_rect(hwnd)
        cls_name = _window_class(hwnd)
        exe = _process_image_path(int(pid.value))
        app_name = Path(exe).name if exe else cls_name
        is_chromium = _is_chromium_window(cls_name, app_name)
        ext_browser = _is_external_browser(cls_name, app_name)

        if state == "minimized":
            return dict(
                ok=False,
                errorCode="window_minimized",
                windowState="minimized",
                targetId=f"win:{hwnd:x}",
                title=title,
                appName=app_name,
                elevated=elevated,
                error="目标窗口处于最小化状态，无法读取完整控件或实时画面。",
            )

        self._show_background_hud(hwnd, "后台操作中", title=title, ttl_sec=6.0)

        controls: list[dict] = []
        doc_texts: list[str] = []
        text_meta: dict = dict(treeBudgetTruncated=False, singleNodeTruncated=False, offscreenTextSkipped=False)
        document_found = False
        web_content_count = 0
        node_limit = max(10, min(int(max_nodes), 400))

        if self._uia_ptr:
            render_hwnd = _find_chromium_render_hwnd(hwnd) if is_chromium else 0
            if is_chromium:
                _wake_chromium_uia(hwnd, render_hwnd)

            doc_controls: list[dict] = []
            # 1. 对 Chromium/Edge 优先直挂 Chrome_RenderWidgetHostHWND 网页文档子树（不被外层工具栏控件挤占）
            if render_hwnd:
                doc_budget = max(node_limit - 36, node_limit // 2)
                for attempt in range(2):
                    doc_ptr = ctypes.c_void_p()
                    hr_d = _vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], render_hwnd, ctypes.byref(doc_ptr))
                    if hr_d == 0 and doc_ptr.value:
                        try:
                            doc_texts.clear()
                            text_meta.update(treeBudgetTruncated=False, singleNodeTruncated=False, offscreenTextSkipped=False)
                            doc_controls = self._walk_uia(
                                doc_ptr.value,
                                max_nodes=doc_budget,
                                source_hwnd=render_hwnd,
                                skip_empty_containers=True,
                                visited_multiplier=24,
                                text_collector=doc_texts,
                                text_meta=text_meta,
                                skip_offscreen_controls=is_chromium,
                            )
                        finally:
                            _com_release(doc_ptr)
                    if len(doc_controls) > 1:
                        document_found = True
                        break
                    if attempt == 0:
                        time.sleep(0.18)

            # 2. 遍历顶层窗口（外部浏览器若未拿到 Document 子树，绝不把外层浏览器工具栏文字误标为网页正文）
            el_ptr = ctypes.c_void_p()
            hr = _vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], hwnd, ctypes.byref(el_ptr))
            if hr == 0 and el_ptr.value:
                found_docs: list[int] = []
                try:
                    outer_budget = min(36, max(12, node_limit - len(doc_controls))) if doc_controls else node_limit
                    collect_outer_text = (not doc_controls) and (not ext_browser)
                    outer_controls = self._walk_uia(
                        el_ptr.value,
                        max_nodes=outer_budget,
                        source_hwnd=hwnd,
                        skip_empty_containers=True,
                        visited_multiplier=12 if is_chromium else 4,
                        text_collector=doc_texts if collect_outer_text else None,
                        text_meta=text_meta if collect_outer_text else None,
                        stop_at_document=is_chromium,
                        found_documents=found_docs if (is_chromium and not doc_controls) else None,
                        skip_offscreen_controls=is_chromium,
                    )
                    controls.extend(outer_controls)
                    # 若 Chromium 未暴露独立 Chrome_RenderWidgetHostHWND，但在外层树里遇到了 Document 节点，给它单独预算深挖
                    if not doc_controls and found_docs:
                        document_found = True
                        doc_budget = max(node_limit - min(len(outer_controls), 40), node_limit // 2)
                        if len(controls) > 40:
                            controls = controls[:40]
                        doc_texts.clear()
                        text_meta.update(treeBudgetTruncated=False, singleNodeTruncated=False, offscreenTextSkipped=False)
                        for d_ptr in found_docs:
                            sub = self._walk_uia(
                                d_ptr,
                                max_nodes=max(10, doc_budget - len(doc_controls)),
                                start_index=len(controls) + len(doc_controls),
                                source_hwnd=hwnd,
                                skip_empty_containers=True,
                                visited_multiplier=24,
                                text_collector=doc_texts,
                                text_meta=text_meta,
                                skip_offscreen_controls=is_chromium,
                            )
                            doc_controls.extend(sub)
                            if len(doc_controls) >= doc_budget:
                                text_meta["treeBudgetTruncated"] = True
                                break
                finally:
                    for d_ptr in found_docs:
                        _com_release(d_ptr)
                    _com_release(el_ptr)

            if doc_controls:
                document_found = True
                web_content_count = len(doc_controls)
                base_idx = len(controls)
                for offset, item in enumerate(doc_controls):
                    item["elementId"] = f"el_{base_idx + offset}"
                    controls.append(item)
            else:
                document_found = any(c.get("role") == "Document" for c in controls)
                if ext_browser and not document_found:
                    doc_texts.clear()

        raw_control_count = len(controls)
        controls, pruned_control_count = _dedupe_and_prune_controls(
            controls, w_rect, max_nodes=node_limit,
        )
        if web_content_count > len(controls):
            web_content_count = len(controls)

        text_off = max(0, int(text_offset or 0))
        text_lim = max(200, min(int(max_text_chars or 6000), 20000))
        content_text_full = "\n".join(doc_texts).strip()
        content_text = content_text_full[text_off:text_off + text_lim] if content_text_full else ""
        content_text_has_more = (text_off + len(content_text)) < len(content_text_full)
        trunc_reasons: list[str] = []
        if content_text_has_more:
            trunc_reasons.append("slice_limit")
        if text_meta.get("treeBudgetTruncated"):
            trunc_reasons.append("tree_budget_limit")
        if text_meta.get("singleNodeTruncated"):
            trunc_reasons.append("single_node_limit")
        if text_meta.get("offscreenTextSkipped"):
            trunc_reasons.append("offscreen_nodes_present")
        content_text_complete = bool(content_text_full) and (not trunc_reasons)
        content_text_source = "uia_document_tree" if document_found else "uia_window_controls"

        self._snap_seq += 1
        snap_ver = f"sv_{self._snap_seq:04d}"

        image = None
        capture_error = None
        ocr_mode = str(ocr or "auto").strip().lower()
        want_image = capture in {"window", "region"}
        want_ocr_only = (not want_image) and (ocr_mode == "always")
        cap = None
        crop = crop_bounds
        if want_image or want_ocr_only:
            if capture == "region" and not crop and element_id:
                hit = next((c for c in controls if c["elementId"] == element_id), None)
                if hit and hit.get("bounds"):
                    b = hit["bounds"]
                    crop = [b[0] - w_rect[0], b[1] - w_rect[1], b[2], b[3]]
            cap = self._capture_single_window_png(
                hwnd,
                crop if capture == "region" else None,
                zoom_scale=zoom_scale if want_image else 1.0,
                include_raw_png=True,
            )
            if cap.get("ok") and want_image:
                image = dict(
                    name=f"{title[:40] or 'window'}_{snap_ver}.png",
                    bytes=cap["bytes"],
                    hash=cap["hash"],
                    mime="image/png",
                    format="PNG",
                    width=cap["width"],
                    height=cap["height"],
                    data_url=cap["data_url"],
                    source=dict(kind="desktop-capture", targetId=f"win:{hwnd:x}", captureMode=capture, crop=crop),
                )
            elif not cap.get("ok"):
                capture_error = cap.get("error") or cap.get("errorCode")

        # 对自绘窗口（UIA 控件稀少/无正文）、局部区域抓图，或抓了整窗且 Chromium/Electron 控件树撞上预算截断时，默认自动运行 Windows 本地 OCR
        ocr_lines: list[dict] = []
        ocr_meta: dict = {}
        sparse_uia = (len(controls) <= 12) or (not content_text_full)
        incomplete_chromium_tree = bool(
            is_chromium and (not content_text_complete or "tree_budget_limit" in trunc_reasons)
        )
        should_run_ocr = (
            cap is not None
            and cap.get("ok")
            and ocr_mode != "off"
            and (
                ocr_mode == "always"
                or capture == "region"
                or sparse_uia
                or (want_image and incomplete_chromium_tree)
            )
        )
        orig_png = cap.pop("_orig_png", b"") if isinstance(cap, dict) else b""
        if should_run_ocr and orig_png:
            crop_origin = tuple(cap.get("cropOrigin") or [0, 0])
            ocr_scale = float(zoom_scale) if zoom_scale is not None else _choose_ocr_scale(
                cap.get("origWidth", 0), cap.get("origHeight", 0), is_region=(capture == "region"),
            )
            ocr_res = self._ocr.recognize_png(orig_png, offset_xy=crop_origin, scale=ocr_scale)
            if ocr_res.get("ok"):
                ocr_lines = ocr_res.get("lines") or []
                ocr_full = _OCR.format_ocr_lines_text(ocr_lines)
                ocr_meta = {
                    "ocrLang": ocr_res.get("lang", ""),
                    "ocrElapsedMs": ocr_res.get("elapsedMs", 0),
                    "ocrLineCount": len(ocr_lines),
                    "ocrClippedCount": sum(1 for ln in ocr_lines if ln.get("clipped")),
                    "ocrLines": [
                        {
                            **{k: ln[k] for k in ("id", "text", "bounds", "center")},
                            **({"clipped": True, "clippedEdges": ln["clippedEdges"]} if ln.get("clipped") else {}),
                        }
                        for ln in ocr_lines[:200]
                    ],
                    **({"ocrText": ocr_full[:text_lim]} if ocr_full else {}),
                }
            else:
                ocr_meta = {"ocrError": ocr_res.get("error", "ocr_failed")}

        unexpanded_items = (
            _OCR.detect_unexpanded_items(ocr_lines, controls=controls, window_origin=(w_rect[0], w_rect[1]))
            if hasattr(_OCR, "detect_unexpanded_items")
            else []
        )

        self._snapshots[snap_ver] = dict(
            hwnd=hwnd,
            controls={c["elementId"]: c for c in controls},
            windowBounds=list(w_rect),
            windowSize=[w_rect[2], w_rect[3]],
            frameHash=(cap.get("frameHash") if isinstance(cap, dict) and cap.get("ok") else ""),
            ocrLines=ocr_lines,
            capturedAt=time.monotonic(),
        )
        if len(self._snapshots) > 24:
            oldest = sorted(self._snapshots.keys())[0]
            self._snapshots.pop(oldest, None)

        def _export_control(ctrl: dict) -> dict:
            out_c = {k: v for k, v in ctrl.items() if k not in {"runtimeId", "sourceHwnd"}}
            b = out_c.get("bounds")
            if isinstance(b, list) and len(b) == 4:
                out_c["relBounds"] = [int(b[0]) - w_rect[0], int(b[1]) - w_rect[1], int(b[2]), int(b[3])]
            return out_c

        return dict(
            ok=True,
            targetId=f"win:{hwnd:x}",
            snapshotVersion=snap_ver,
            executionBackend="host_desktop_elevated" if self._self_elevated else "host_desktop",
            inputIsolation="non_intrusive_uia",
            canObserve=True,
            canUiaControl=True,
            isolatedInput=False,
            isExternalBrowser=ext_browser,
            documentFound=document_found,
            webContentControlCount=web_content_count,
            title=title,
            appName=app_name,
            pid=int(pid.value),
            elevated=elevated,
            selfElevated=self._self_elevated,
            windowState=state,
            bounds=dict(x=w_rect[0], y=w_rect[1], w=w_rect[2], h=w_rect[3]),
            coordinateSystem="controls[].bounds=screen_abs; controls[].relBounds/ocrLines[].bounds/unexpandedItems[].bounds/crop_bounds/region_bounds=window_relative",
            elapsedMs=int((time.monotonic() - t0) * 1000),
            controlCount=len(controls),
            **({"prunedControlCount": pruned_control_count, "rawControlCount": raw_control_count} if pruned_control_count > 0 else {}),
            controls=[_export_control(c) for c in controls],
            **({
                "contentText": content_text,
                "contentTextOffset": text_off,
                "contentTextLength": len(content_text_full),
                "contentTextHasMore": content_text_has_more,
                **({"contentTextNextOffset": text_off + len(content_text)} if content_text_has_more else {}),
                "contentTextComplete": content_text_complete,
                "contentTextSource": content_text_source,
                **({"contentTextTruncatedReasons": trunc_reasons} if trunc_reasons else {}),
            } if content_text_full else {}),
            **ocr_meta,
            **({
                "unexpandedItems": unexpanded_items,
                "unexpandedNotice": (
                    f"当前画面检测到 {len(unexpanded_items)} 处带文本/标签的未展开项（opened=false，坐标均为窗口相对坐标）；"
                    "纯视觉动图/图片表情无文字标签，仍需结合窗口截图核对。未点开前请明确告知用户「仅看到存在、未读取内部内容」。"
                ),
            } if unexpanded_items else {}),
            **({"visualOnlyNotice": _VISUAL_ONLY_NOTICE} if (image or ocr_lines) and sparse_uia else {}),
            **({"chromiumHiddenControlNotice": "Chromium/Electron 控件树可能包含未弹出的隐藏菜单节点（如发送方式提示），操作前请以当前画面可见内容为准。"} if is_chromium else {}),
            **({"image": image} if image else {}),
            **({"appliedZoomScale": cap["appliedScale"]} if isinstance(cap, dict) and cap.get("appliedScale", 1.0) > 1.05 else {}),
            **({"captureError": capture_error} if capture_error else {}),
        )

    # -------- 5. 非侵入原生 COM UIA 语义操作（绝不静默降级 SendInput） --------
    def act_uia(self, *, hwnd: int, action: str, snapshot_version: str = "",
                element_id: str = "", aid: str = "", name: str = "", value: str = "") -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        if not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化")

        pid = wt.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        elevated = bool(_is_process_elevated(int(pid.value)))
        if elevated and not self._self_elevated:
            return dict(
                ok=False,
                errorCode="elevated_target",
                inputOccupied=False,
                elevated=True,
                error="目标窗口以管理员权限运行，当前普通权限助手受 Windows UIPI 隔离限制；经用户同意后可通过原生 UAC 拉起临时高权限助手。",
            )

        self._show_background_hud(hwnd, "后台操作中", ttl_sec=6.0)

        snap_el = None
        if snapshot_version and element_id:
            snap_el = (self._snapshots.get(snapshot_version) or {}).get("controls", {}).get(element_id)
        if not snap_el and element_id:
            # 兜底在最近快照里查同 elementId
            for snap in reversed(list(self._snapshots.values())):
                if snap.get("hwnd") == hwnd and element_id in snap.get("controls", {}):
                    snap_el = snap["controls"][element_id]
                    break

        search_hwnds: list[int] = []
        snap_src = int((snap_el or {}).get("sourceHwnd") or 0)
        if snap_src and _user32.IsWindow(snap_src):
            search_hwnds.append(snap_src)
        if hwnd not in search_hwnds:
            search_hwnds.append(hwnd)

        root_ptr = ctypes.c_void_p()
        target_ptr = 0
        for candidate_hwnd in search_hwnds:
            cand_root = ctypes.c_void_p()
            hr = _vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], candidate_hwnd, ctypes.byref(cand_root))
            if hr != 0 or not cand_root.value:
                continue
            found_ptr = self._find_element_by_ref(
                cand_root.value,
                runtime_id=(snap_el or {}).get("runtimeId"),
                aid=aid or (snap_el or {}).get("aid", ""),
                name=name or (snap_el or {}).get("name", ""),
                role=(snap_el or {}).get("role", ""),
            )
            if found_ptr:
                root_ptr = cand_root
                target_ptr = found_ptr
                break
            _com_release(cand_root)

        if not target_ptr:
            if (action or "").strip().lower() == "scroll":
                return self._scroll_background_wheel_verified(
                    hwnd,
                    direction=str(value or "down"),
                    region_bounds=None,
                )
            return dict(ok=False, errorCode="element_not_found", inputOccupied=False, error="未在当前窗口找到目标控件，请先重新观测")

        w_rect = _window_rect(hwnd)
        el_rc = wt.RECT()
        _vtbl_call(target_ptr, 43, ctypes.c_long, [ctypes.POINTER(wt.RECT)], ctypes.byref(el_rc))
        el_bounds = [int(el_rc.left), int(el_rc.top), max(0, int(el_rc.right - el_rc.left)), max(0, int(el_rc.bottom - el_rc.top))]

        try:

            fg_before = int(_user32.GetForegroundWindow() or 0)
            action_l = (action or "").lower()
            pat_map = {
                "invoke": (UIA_INVOKE_PATTERN_ID, IID_INVOKE, 3),
                "select": (UIA_SELECTION_ITEM_PATTERN_ID, IID_SELECTION_ITEM, 3),
                "set_value": (UIA_VALUE_PATTERN_ID, IID_VALUE, 3),
                "toggle": (UIA_TOGGLE_PATTERN_ID, IID_TOGGLE, 3),
                "expand": (UIA_EXPAND_COLLAPSE_PATTERN_ID, IID_EXPAND_COLLAPSE, 3),
                "collapse": (UIA_EXPAND_COLLAPSE_PATTERN_ID, IID_EXPAND_COLLAPSE, 4),
                "scroll": (UIA_SCROLL_PATTERN_ID, IID_SCROLL, 3),
            }
            if action_l not in pat_map:
                return dict(ok=False, errorCode="unsupported_uia_action", inputOccupied=False, error=f"不支持的 UIA 动作：{action}")

            pat_id, pat_iid, slot = pat_map[action_l]
            pat_ptr = ctypes.c_void_p()
            hr_p = _vtbl_call(
                target_ptr, 14, ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                pat_id, ctypes.byref(pat_iid), ctypes.byref(pat_ptr),
            )
            if hr_p != 0 or not pat_ptr.value:
                if action_l == "scroll":
                    return self._scroll_background_wheel_verified(
                        hwnd,
                        direction=str(value or "down"),
                        el_bounds=el_bounds,
                    )
                return dict(
                    ok=False,
                    errorCode="control_not_actionable",
                    inputOccupied=False,
                    detail=f"控件未暴露 {action_l} 所需的 UIA 模式（可能属于自绘画布或非标准控件）；未静默使用真实键鼠。",
                )

            verified_value = None
            value_matched = None
            try:
                if action_l == "set_value":
                    control, control_class = _native_control(hwnd, target_ptr)
                    edit = control if control_class == "edit" else 0
                    rich_edit = control_class in {"richedit50w", "richedit20w"}
                    # WM_SETTEXT 能改只读框，直填前保留原来由 ValuePattern 执行的可写性检查。
                    if edit and (not _user32.IsWindowEnabled(edit) or _user32.GetWindowLongW(edit, GWL_STYLE) & ES_READONLY):
                        return dict(ok=False, errorCode="control_not_actionable", inputOccupied=False,
                                    detail="输入框已禁用或只读，未填写。")
                    expected = str(value or "")
                    bstr = _oleaut32.SysAllocString(expected)
                    try:
                        if edit:
                            # 标准 Edit 的 UIA SetValue 会激活目标窗。只给输入框发文字，仍用 UIA 读回核对。
                            if not _user32.SendMessageW(edit, WM_SETTEXT, 0, bstr):
                                return dict(ok=False, errorCode="uia_action_failed", inputOccupied=False,
                                            error="Windows 输入框未接受填写。")
                            hr_act = 0
                        else:
                            hr_act = _vtbl_call(pat_ptr.value, slot, ctypes.c_long, [ctypes.c_void_p], bstr)
                    finally:
                        _oleaut32.SysFreeString(bstr)
                    if hr_act == 0:
                        chromium = not edit and _is_chromium_window(_window_class(hwnd), "")
                        verified_value = _read_back_value(pat_ptr.value, expected, chromium=chromium)
                        if rich_edit and verified_value is not None:
                            verified_value, value_matched = _verify_rich_edit(control, verified_value, expected)
                        elif verified_value is not None or chromium:
                            value_matched = verified_value == expected
                elif action_l in _BUTTON_STYLES:
                    button, control_class = _native_control(hwnd, target_ptr)
                    if control_class == "button" and (_user32.GetWindowLongW(button, GWL_STYLE) & BS_TYPEMASK) in _BUTTON_STYLES[action_l]:
                        if not _user32.IsWindowEnabled(button):
                            return dict(ok=False, errorCode="control_not_actionable", inputOccupied=False,
                                        detail="按钮已禁用，未点击。")
                        # BM_CLICK 和键盘按下都会抢焦点。只给该按钮设置按下态并通知释放，
                        # 让控件自己处理点击、三态切换和单选互斥。没有按键进入系统输入队列。
                        _user32.SendMessageW(button, BM_SETSTATE, 1, 0)
                        # 空格的扫描码 0x39，已按下、释放、重复次数 1。
                        _user32.SendMessageW(button, WM_KEYUP, VK_SPACE, 0xC0390001)
                        hr_act = 0
                    else:
                        hr_act = _vtbl_call(pat_ptr.value, slot, ctypes.c_long, [])
                elif action_l == "scroll":
                    # ScrollAmount: NoAmount=2, LargeDecrement=0, SmallDecrement=1, LargeIncrement=3, SmallIncrement=4
                    direction = str(value or "down").lower()
                    h_amt, v_amt = 2, 2
                    if direction == "down":
                        v_amt = 3
                    elif direction == "up":
                        v_amt = 0
                    elif direction == "right":
                        h_amt = 3
                    elif direction == "left":
                        h_amt = 0
                    hr_act = _vtbl_call(pat_ptr.value, slot, ctypes.c_long, [ctypes.c_int, ctypes.c_int], h_amt, v_amt)
                else:
                    hr_act = _vtbl_call(pat_ptr.value, slot, ctypes.c_long, [])
            finally:
                _com_release(pat_ptr)

            fg_after = int(_user32.GetForegroundWindow() or 0)
            focus_stolen = (fg_before != 0 and fg_after != fg_before)
            if hr_act != 0:
                return dict(
                    ok=False,
                    errorCode="uia_action_failed",
                    hresult=f"0x{hr_act & 0xffffffff:08x}",
                    inputOccupied=False,
                    focusStolenByApp=focus_stolen,
                    error=f"UIA {action_l} 执行返回错误 0x{hr_act & 0xffffffff:08x}",
                )
            res = dict(
                ok=True,
                status="control_acted",
                action=action_l,
                inputOccupied=False,
                focusStolenByApp=focus_stolen,
                elementBounds=el_bounds,
                windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w_rect[2], h=w_rect[3]),
            )
            if action_l == "set_value" and (chromium or rich_edit) and value_matched is False:
                res.update(ok=False, status="value_unconfirmed", errorCode="value_unconfirmed",
                           valueMatched=False, error="已执行一次填写，但未核对到目标文字。请先查看输入框当前内容。")
            if verified_value is not None:
                res["verifiedValue"] = verified_value
                res["valueMatched"] = value_matched
            return res
        finally:
            if target_ptr:
                _com_release(target_ptr)
            _com_release(root_ptr)

    # -------- 6. 真实键鼠输入通道 --------
    def _get_coop(self) -> _COOP.CooperativeInputController:
        coop = getattr(self, "_coop", None)
        if coop is None:
            coop = _COOP.CooperativeInputController()
            self._coop = coop
        return coop

    def _show_background_hud(self, hwnd: int | None, verb: str = "后台操作中", *, title: str = "", ttl_sec: float = 6.0) -> None:
        hud = getattr(self, "_hud", None)
        if hud is not None:
            try:
                t = str(title or (_window_title(hwnd) if hwnd else "") or "").strip()
                t_short = t[:10].strip()
                lbl = f"{t_short} {verb}" if t_short else verb
                hud.show_background(lbl, ttl_sec=ttl_sec)
            except Exception:
                pass
        cur = getattr(self, "_cursor", None)
        if cur is not None:
            try:
                # 进入 Computer Use 即常驻后台态光学眼指针，直到整轮结束（clear_focus）自动还原
                cur.set_background(ttl_sec=_CURSOR._SESSION_WATCHDOG_TTL_SEC)
            except Exception:
                pass

    def _emit_coop_status(
        self,
        hwnd: int | None,
        status_path: str,
        stage: str,
        label: str,
        *,
        pointer_xy: list[int] | None = None,
        relative_to_window: bool = True,
        progress: float | None = None,
        ttl_sec: float | None = None,
    ) -> None:
        owner_map = {
            "notice": "pending",
            "borrowing": "modot",
            "yielding": "user",
            "released": "user",
        }
        if status_path:
            if stage == "cleared":
                _COOP.write_coop_status(status_path, None)
            else:
                payload = dict(
                    stage=stage,
                    label=str(label or "")[:100],
                    inputOwner=owner_map.get(stage, "user"),
                    targetId=(f"win:{int(hwnd):x}" if hwnd else ""),
                )
                if progress is not None:
                    payload["progress"] = round(max(0.0, min(1.0, float(progress))), 3)
                if ttl_sec is not None:
                    payload["expiresAt"] = time.time() + max(0.3, float(ttl_sec))
                _COOP.write_coop_status(status_path, payload)
        cur = getattr(self, "_cursor", None)
        if cur is not None:
            try:
                if stage == "cleared":
                    if getattr(cur, "_session_active", False):
                        cur.set_stage("background", ttl_sec=_CURSOR._SESSION_WATCHDOG_TTL_SEC)
                    else:
                        cur.restore()
                else:
                    cur.set_stage(stage, progress=progress, ttl_sec=float(ttl_sec or 14.0))
            except Exception:
                pass
        hud = getattr(self, "_hud", None)
        if hud is not None:
            try:
                if stage == "cleared":
                    hud.clear()
                else:
                    hud.show(stage, str(label or "")[:96], progress=progress, ttl_sec=float(ttl_sec or 14.0))
            except Exception:
                pass
        # 键鼠归属与倒计时提示统一由同步系统指针 + 贴身跟随真实光标的 _Win32CoopHud 呈现，清除旧窗口角落浮层避免视觉分散
        ov = getattr(self, "_overlay", None)
        if ov is not None:
            try:
                ov.clear()
            except Exception:
                pass

    def _emit_coop_released(
        self,
        hwnd: int | None,
        status_path: str,
        *,
        cancelled: bool = False,
        focus_restored: bool = False,
    ) -> None:
        if cancelled:
            lbl = "已停止 · 键鼠归你"
        elif focus_restored:
            lbl = "已完成 · 已还原前台"
        else:
            lbl = "已完成 · 键鼠已归还"
        self._emit_coop_status(
            hwnd,
            status_path,
            "released",
            lbl,
            ttl_sec=_COOP.RELEASED_BANNER_TTL_SEC,
        )

    _SELF_MONITOR_TITLES = frozenset({
        "Modot · 桌面监看",
        "Modot · Desktop monitor",
        "Modot · 浏览器监看",
        "Modot · Browser monitor",
    })

    def _dodge_self_monitor_window(self, mon_hwnd: int, avoid_x: int, avoid_y: int) -> bool:
        """若挡住点击目标的是 Modot 自己的置顶监看小窗，立刻把它平稳挪去对角角落，绝不自挡点击。"""
        if not IS_WINDOWS or not mon_hwnd:
            return False
        try:
            mrect = _window_rect(mon_hwnd)
            mw, mh = max(120, mrect[2]), max(80, mrect[3])
            vx = int(_user32.GetSystemMetrics(76) or 0)
            vy = int(_user32.GetSystemMetrics(77) or 0)
            vw = max(800, int(_user32.GetSystemMetrics(78) or _user32.GetSystemMetrics(0) or 1280))
            vh = max(600, int(_user32.GetSystemMetrics(79) or _user32.GetSystemMetrics(1) or 720))
            # 优先右下 -> 左下 -> 右上 -> 左上，选一个完全不包含 (avoid_x, avoid_y) 且最远的角落
            corners = [
                (vx + vw - mw - 24, vy + vh - mh - 64),
                (vx + 24, vy + vh - mh - 64),
                (vx + vw - mw - 24, vy + 24),
                (vx + 24, vy + 24),
            ]
            best = None
            best_dist = -1
            for cx, cy in corners:
                contains = (cx <= avoid_x <= cx + mw) and (cy <= avoid_y <= cy + mh)
                if contains:
                    continue
                dist = (cx + mw // 2 - avoid_x) ** 2 + (cy + mh // 2 - avoid_y) ** 2
                if dist > best_dist:
                    best_dist = dist
                    best = (cx, cy)
            if best is None:
                return False
            # SWP_NOACTIVATE(0x0010) | SWP_NOSIZE(0x0001) | SWP_NOZORDER(0x0004)
            ok = bool(_user32.SetWindowPos(mon_hwnd, wt.HWND(0), int(best[0]), int(best[1]), 0, 0, 0x0010 | 0x0001 | 0x0004))
            if ok:
                time.sleep(0.025)
            return ok
        except Exception:
            return False

    def _check_point_occlusion(self, hwnd: int | None, abs_x: int, abs_y: int) -> dict | None:
        """点前硬核验：综合 WindowFromPoint（中心+紧邻四点）与 Z 序可见边框核查目标落点是否真正暴露给 hwnd；若是自家监看小窗则自动让位，其余遮挡直接拒点且 0 碰鼠标。"""
        if not IS_WINDOWS or not hwnd:
            return None
        if _user32.IsIconic(hwnd):
            return dict(
                ok=False,
                status="window_minimized",
                errorCode="window_minimized",
                occluded=True,
                inputOccupied=False,
                pointerXY=[int(abs_x), int(abs_y)],
                error="目标窗口已最小化，未借用鼠标也未执行点击。",
            )
        ax, ay = int(abs_x), int(abs_y)
        wr = _window_rect(int(hwnd))
        probe_pts = [(ax, ay)]
        if wr[2] > 12 and wr[3] > 12:
            for dx, dy in ((-3, -3), (3, -3), (-3, 3), (3, 3)):
                nx = max(wr[0] + 1, min(wr[0] + wr[2] - 2, ax + dx))
                ny = max(wr[1] + 1, min(wr[1] + wr[3] - 2, ay + dy))
                if (nx, ny) not in probe_pts:
                    probe_pts.append((nx, ny))

        def _detect_occluder() -> tuple[int, str]:
            # 1. 先检查 Z 序上方的真实可见窗口（防 Electron/自绘窗上沿边框绕过单点 WindowFromPoint）
            z_occ = _find_occluding_window_in_zorder(int(hwnd), ax, ay)
            if z_occ:
                return z_occ, _window_title(z_occ)
            # 2. 再检查中心点与紧邻四点的命中归属
            for px, py in probe_pts:
                if not _point_belongs_to_hwnd(int(hwnd), px, py):
                    h_at = int(_user32.WindowFromPoint(wt.POINT(px, py)) or 0)
                    root_at = int(_user32.GetAncestor(h_at, GA_ROOT) or h_at) if h_at else 0
                    if root_at and root_at != int(hwnd):
                        return root_at, _window_title(root_at)
                    return h_at, (_window_title(h_at) if h_at else "")
            return 0, ""

        occ_hwnd, occ_title = _detect_occluder()
        if not occ_hwnd:
            return None
        # 如果挡住落点的是 Modot 自己的置顶监看小窗，立刻把它挪去远离目标点的角落再复核
        if occ_title in self._SELF_MONITOR_TITLES:
            if self._dodge_self_monitor_window(occ_hwnd, ax, ay):
                occ_hwnd, occ_title = _detect_occluder()
                if not occ_hwnd:
                    return None
        occ_label = occ_title or "其他前置窗口"
        return dict(
            ok=False,
            status="target_occluded",
            errorCode="target_occluded",
            occluded=True,
            occludedBy=occ_title,
            inputOccupied=False,
            pointerXY=[ax, ay],
            error=(
                f"目标点击位置 ({ax}, {ay}) 当前被窗口「{occ_label}」遮挡，"
                "未借用鼠标也未执行点击。请先露出目标窗口对应区域后再试，切勿宣称已点到。"
            ),
        )

    def _scroll_background_wheel_verified(
        self,
        hwnd: int,
        *,
        direction: str = "down",
        delta: int | None = None,
        region_bounds: list[int] | None = None,
        el_bounds: list[int] | None = None,
        settle_ms: int = 220,
    ) -> dict:
        """自绘窗口 UIA ScrollPattern 不可用时的纯后台滚轮兜底：不移动光标、不抢焦点，且以像素变动+OCR 核验是否真翻页。"""
        if not IS_WINDOWS or not hwnd or not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", inputOccupied=False, error="目标窗口已关闭")
        if _user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", inputOccupied=False, error="目标窗口已最小化，无法滚动")
        w_rect = _window_rect(hwnd)
        w, h = w_rect[2], w_rect[3]
        if w <= 0 or h <= 0:
            return dict(ok=False, errorCode="empty_window_size", inputOccupied=False, error="目标窗口尺寸为空")

        dir_l = str(direction or "down").strip().lower()
        if dir_l not in {"up", "down"}:
            return dict(
                ok=False,
                errorCode="control_not_actionable",
                inputOccupied=False,
                detail=f"控件未暴露横向 {dir_l} UIA 滚动模式，未静默使用真实键鼠。",
            )
        mag = abs(int(delta)) if delta else 480
        signed_delta = mag if dir_l == "up" else -mag

        if isinstance(region_bounds, (list, tuple)) and len(region_bounds) == 4:
            rx, ry, rw, rh = [int(v) for v in region_bounds]
            abs_x = w_rect[0] + max(4, min(w - 4, rx + max(1, rw) // 2))
            abs_y = w_rect[1] + max(4, min(h - 4, ry + max(1, rh) // 2))
            crop = [rx, ry, rw, rh]
        elif isinstance(el_bounds, (list, tuple)) and len(el_bounds) == 4 and el_bounds[2] > 4 and el_bounds[3] > 4:
            abs_x = int(el_bounds[0]) + int(el_bounds[2]) // 2
            abs_y = int(el_bounds[1]) + int(el_bounds[3]) // 2
            crop = None
        else:
            abs_x = w_rect[0] + w // 2
            abs_y = w_rect[1] + h // 2
            crop = None

        before_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
        if not before_cap.get("ok"):
            return dict(ok=False, errorCode="scroll_verify_capture_failed", inputOccupied=False,
                        error=f"后台滚轮前抓帧失败：{before_cap.get('error')}")
        before_png = before_cap.pop("_orig_png", b"")
        before_hash = str(before_cap.get("frameHash") or "")

        sent = _COOP.send_background_wheel(hwnd, abs_x, abs_y, signed_delta, user32=_user32)
        if not sent:
            return dict(
                ok=False,
                errorCode="scroll_no_effect",
                inputOccupied=False,
                scrollMethod="background_wheel",
                screenChanged=False,
                error="纯后台滚轮消息发送失败，未触碰鼠标。",
            )
        time.sleep(max(0.05, min(1.0, float(settle_ms) / 1000.0)))

        after_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
        if not after_cap.get("ok"):
            return dict(ok=False, errorCode="scroll_verify_capture_failed", inputOccupied=False,
                        error=f"后台滚轮后抓帧失败：{after_cap.get('error')}")
        after_png = after_cap.pop("_orig_png", b"")
        after_hash = str(after_cap.get("frameHash") or "")
        hash_dist = _OCR.frame_hash_distance(after_hash, before_hash)
        pixel_ratio = _OCR.compute_pixel_change_ratio(before_png, after_png)
        is_chromium_win = _is_chromium_window(_window_class(hwnd), "")
        if is_chromium_win:
            # QQ/Electron 等 Chromium 窗口易受未读红点或光标闪烁干扰，需要更明显的位移才确认后台滚轮生效
            changed = (hash_dist >= 3) or (pixel_ratio >= 0.015)
        else:
            changed = (hash_dist > 1) or (pixel_ratio >= 0.0012)
        if not changed:
            return dict(
                ok=False,
                status="scroll_no_effect",
                errorCode="scroll_no_effect",
                inputOccupied=False,
                scrollMethod="background_wheel",
                screenChanged=False,
                frameHashDistance=hash_dist,
                pixelChangeRatio=round(pixel_ratio, 5),
                error="已尝试纯后台滚轮（未动鼠标），但目标窗口画面未发生变化（可能已触顶/触底，或该控件不响应后台滚轮），请勿宣称已翻页。",
            )

        bg_supported = getattr(self, "_bg_wheel_supported_keys", None)
        if isinstance(bg_supported, set) and not is_chromium:
            bucket = self._scroll_region_bucket(crop, w, h)
            bg_supported.add((int(hwnd), bucket, dir_l))

        ocr_extra: dict = {}
        ocr_worker = getattr(self, "_ocr", None)
        if ocr_worker is not None and after_png:
            crop_origin = tuple(after_cap.get("cropOrigin") or [0, 0])
            ocr_scale = _choose_ocr_scale(
                after_cap.get("origWidth", w), after_cap.get("origHeight", h), is_region=(crop is not None),
            )
            ocr_res = ocr_worker.recognize_png(after_png, offset_xy=crop_origin, scale=ocr_scale)
            if ocr_res.get("ok"):
                ocr_lines = ocr_res.get("lines") or []
                ocr_text = _OCR.format_ocr_lines_text(ocr_lines)
                ocr_extra = {
                    "ocrLineCount": len(ocr_lines),
                    "ocrClippedCount": sum(1 for ln in ocr_lines if ln.get("clipped")),
                    "ocrLines": [
                        {
                            **{k: ln[k] for k in ("id", "text", "bounds", "center")},
                            **({"clipped": True, "clippedEdges": ln["clippedEdges"]} if ln.get("clipped") else {}),
                        }
                        for ln in ocr_lines[:200]
                    ],
                    **({"ocrText": ocr_text[:6000]} if ocr_text else {}),
                }
        return dict(
            ok=True,
            status="scrolled_background_wheel",
            inputOccupied=False,
            focusStolenByApp=False,
            scrollMethod="background_wheel",
            direction=dir_l,
            screenChanged=True,
            frameHashDistance=hash_dist,
            pixelChangeRatio=round(pixel_ratio, 5),
            title=_window_title(hwnd),
            windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w, h=h),
            pointerXY=[abs_x, abs_y],
            visualOnlyNotice=_VISUAL_ONLY_NOTICE,
            **ocr_extra,
        )

    def _check_snapshot_size_guard(self, hwnd: int | None, snapshot_version: str) -> dict | None:
        """若传入了 snapshot_version 且目标窗口尺寸已经变化，立即作废旧坐标点击。"""
        if not hwnd or not snapshot_version:
            return None
        snaps = getattr(self, "_snapshots", None) or {}
        snap = snaps.get(snapshot_version)
        if not snap or snap.get("hwnd") != hwnd:
            return None
        snap_size = snap.get("windowSize")
        if not isinstance(snap_size, list) or len(snap_size) != 2:
            return None
        w_rect = _window_rect(hwnd)
        cur_w, cur_h = w_rect[2], w_rect[3]
        if abs(cur_w - int(snap_size[0])) > 4 or abs(cur_h - int(snap_size[1])) > 4:
            return dict(
                ok=False,
                errorCode="window_resized",
                staleSnapshot=True,
                inputOccupied=False,
                previousSize=snap_size,
                currentSize=[cur_w, cur_h],
                windowBounds=dict(x=w_rect[0], y=w_rect[1], w=cur_w, h=cur_h),
                error=(
                    f"目标窗口尺寸已由 {snap_size[0]}x{snap_size[1]} 变为 {cur_w}x{cur_h}，"
                    "旧快照坐标已作废，未执行点击。请重新 desktop_observe 或改用 click_text 按文字点击。"
                ),
            )
        return None

    def act_input(self, *, hwnd: int | None, steps: list[dict], relative_to_window: bool = True,
                  check_active_user_input: bool = True, enable_physical_brake: bool = True,
                  snapshot_version: str = "", anchor_text: str = "", region_bounds: list[int] | None = None,
                  restore_cursor: bool = False, restore_focus: bool = False,
                  cooperative: bool = False, auto_foreground: bool = False, check_occlusion: bool = False,
                  emit_release: bool = True,
                  notice_ms: int | None = None,
                  idle_wait_ms: int = _COOP.DEFAULT_MOUSE_IDLE_MS,
                  typing_idle_ms: int = _COOP.DEFAULT_TYPING_IDLE_MS,
                  max_wait_ms: int = _COOP.DEFAULT_MAX_WAIT_MS,
                  max_yields: int = _COOP.DEFAULT_MAX_YIELDS,
                  status_path: str = "") -> dict:
        """执行真实系统键鼠动作序列（支持切前台倒计时预告、全程键鼠归属提示、1ms 零拔河让路与稳定操控）。

        特性：
            - 窗口尺寸护栏：传 `snapshot_version` 时先核对当前窗口宽高，尺寸变化即作废旧点击；
            - 点前文字锚定：传 `anchor_text` 时先抓实时帧做本地 OCR 复核位置，漂移则追随实时坐标，消失则拒点；
            - 预告先行 + 稳定接管（`cooperative=True, auto_foreground=True`）：需要切前台或首次借用键鼠前，
              在屏幕顶部居中展示 1.5s 实时倒计时条（动鼠暂缓、按 Esc 立刻取消且绝不切窗）；倒计时结束后再礼貌
              将目标窗切至前台并二次校验遮挡，连招期间不再反复闪切焦点；
            - 全程键鼠归属提示：操作中明示「Modot 正在使用键鼠」，让出时明示「键鼠已还给你」，完成后短暂提示
              「Modot 已用完并归还键鼠」并自动隐去。
        """
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        if hwnd and not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if hwnd:
            pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if bool(_is_process_elevated(int(pid.value))) and not self._self_elevated:
                return dict(ok=False, errorCode="elevated_target", inputOccupied=False,
                            error="目标窗口为管理员权限，需经用户同意并通过原生 UAC 提权助手后再输入。")

        resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
        if resized_err is not None:
            return resized_err

        effective_steps = [dict(s) if isinstance(s, dict) else s for s in (steps or [])]
        coop = self._get_coop() if cooperative else None
        target_title = _window_title(hwnd) if (cooperative and hwnd) else ""
        needs_fg_initially = bool(cooperative and auto_foreground and hwnd and int(_user32.GetForegroundWindow() or 0) != int(hwnd))
        first_notice_ms = 0
        if cooperative and coop is not None:
            if notice_ms is not None:
                first_notice_ms = max(0, int(notice_ms))
            elif needs_fg_initially or coop.needs_pre_notice():
                first_notice_ms = _COOP.DEFAULT_NOTICE_MS

        # 若非协作模式，保留原有的毫秒级按住检测（兼顾既有单元测试语义）
        if not cooperative and check_active_user_input:
            for vk in (0x01, 0x02, 0x10, 0x11, 0x12):  # LBUTTON, RBUTTON, SHIFT, CTRL, ALT
                if _user32.GetAsyncKeyState(vk) & 0x8000:
                    return dict(ok=False, status="user_input_active", inputOccupied=False,
                                error="检测到用户正在按住鼠标或快捷键，已推迟键鼠接管，请松手后重试。")

        start_idx = 0
        yield_count = 0
        total_wait_ms = 0
        total_borrow_ms = 0
        noticed_any = False
        cursor_restored_any = False
        focus_restored_any = False
        anchor_verified: dict | None = None
        required_idle_ms = max(0, int(idle_wait_ms))
        overall_deadline = time.monotonic() + max(0.5, float(max_wait_ms) / 1000.0)
        attempt = 0

        def _clear_coop_state() -> None:
            self._emit_coop_status(hwnd, status_path, "cleared", "")

        def _check_steps_occlusion(from_idx: int) -> dict | None:
            if not check_occlusion or not hwnd:
                return None
            wr = _window_rect(hwnd) if relative_to_window else [0, 0, 0, 0]
            for st in effective_steps[from_idx:]:
                if not isinstance(st, dict):
                    continue
                sk = str(st.get("action") or st.get("type") or "").lower()
                if sk in {"click", "click_at", "double_click", "right_click", "scroll_at"} and st.get("x") is not None and st.get("y") is not None:
                    ax = int(wr[0] + int(st["x"]))
                    ay = int(wr[1] + int(st["y"]))
                    occ = self._check_point_occlusion(hwnd, ax, ay)
                    if occ is not None:
                        return occ
                elif sk == "drag":
                    if "from_x" in st and "from_y" in st:
                        ax, ay = int(wr[0] + int(st["from_x"])), int(wr[1] + int(st["from_y"]))
                    elif isinstance(st.get("from"), list) and len(st["from"]) == 2:
                        ax, ay = int(wr[0] + int(st["from"][0])), int(wr[1] + int(st["from"][1]))
                    else:
                        continue
                    occ = self._check_point_occlusion(hwnd, ax, ay)
                    if occ is not None:
                        return occ
            return None

        # 若明确禁止自动切前台（如非协作或手动关闭 auto_foreground），动手前即直接拦截被遮挡目标
        if not anchor_text and not auto_foreground:
            pre_occ = _check_steps_occlusion(0)
            if pre_occ is not None:
                return pre_occ

        while True:
            if cooperative and coop is not None and check_active_user_input:
                will_take_fg = bool(auto_foreground and hwnd and int(_user32.GetForegroundWindow() or 0) != int(hwnd))
                rem_wait_ms = max(50, int((overall_deadline - time.monotonic()) * 1000))
                slot = coop.wait_for_slot(
                    required_idle_ms=required_idle_ms,
                    notice_ms=(first_notice_ms if attempt == 0 else 0),
                    max_wait_ms=rem_wait_ms,
                    on_progress=lambda stg, lbl, prog: self._emit_coop_status(hwnd, status_path, stg, lbl, progress=prog),
                    target_title=target_title,
                    will_take_foreground=will_take_fg,
                )
                total_wait_ms += int(slot.get("waitedMs") or 0)
                noticed_any = noticed_any or bool(slot.get("noticed"))
                if not slot.get("ok"):
                    reason = str(slot.get("reason") or "user_busy_timeout")
                    self._emit_coop_released(hwnd, status_path, cancelled=(reason == "physical_key_esc"))
                    err_msg = (
                        "用户按下 Esc 取消了键鼠借用，后续操作已停止。"
                        if reason == "physical_key_esc"
                        else "检测到用户持续在操作键鼠或菜单，已礼貌让出控制权，稍后空闲时可重试。"
                    )
                    return dict(
                        ok=False,
                        status="reclaimed_by_user",
                        errorCode="reclaimed_by_user",
                        reclaimedByUser=True,
                        reason=reason,
                        inputOccupied=False,
                        cooperativeMode=True,
                        yieldCount=yield_count,
                        idleWaitMs=total_wait_ms,
                        borrowDurationMs=total_borrow_ms,
                        noticed=noticed_any,
                        completedStepIndex=start_idx,
                        totalSteps=len(effective_steps),
                        error=err_msg,
                    )
                if hwnd and not _user32.IsWindow(hwnd):
                    _clear_coop_state()
                    return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
                resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
                if resized_err is not None:
                    _clear_coop_state()
                    return resized_err

            attempt += 1
            fg_before = int(_user32.GetForegroundWindow() or 0) if (restore_focus or cooperative or auto_foreground) else 0
            if cooperative:
                t_short = target_title[:10].strip()
                self._emit_coop_status(
                    hwnd,
                    status_path,
                    "borrowing",
                    f"{t_short} 前台操作中" if t_short else "前台操作中",
                )

            # 预告结束且确认用户空闲后，若目标窗不在前台且允许自动切前台，再礼貌切至前台并短暂等合成稳定
            if cooperative and auto_foreground and hwnd and fg_before != hwnd:
                _COOP.activate_window_briefly(hwnd, user32=_user32, kernel32=_kernel32)
                settle_end = time.monotonic() + 0.15
                while time.monotonic() < settle_end:
                    if coop is not None and coop.is_escape_pressed():
                        self._emit_coop_released(hwnd, status_path, cancelled=True)
                        return dict(
                            ok=False,
                            status="reclaimed_by_user",
                            errorCode="reclaimed_by_user",
                            reclaimedByUser=True,
                            reason="physical_key_esc",
                            inputOccupied=False,
                            cooperativeMode=True,
                            yieldCount=yield_count,
                            idleWaitMs=total_wait_ms,
                            borrowDurationMs=total_borrow_ms,
                            noticed=noticed_any,
                            completedStepIndex=start_idx,
                            totalSteps=len(effective_steps),
                            error="用户按下 Esc 取消了操作，键鼠已交还给你。",
                        )
                    time.sleep(0.015)

            # 首次进入（或协作让路后重试锚定点击）核对点前实时文字，避免列表滚动后错点
            if hwnd and anchor_text and effective_steps and start_idx == 0:
                cap = self._capture_single_window_png(hwnd, region_bounds, zoom_scale=1.0, include_raw_png=True)
                if not cap.get("ok"):
                    _clear_coop_state()
                    return cap
                orig_png = cap.pop("_orig_png", b"")
                crop_origin = tuple(cap.get("cropOrigin") or [0, 0])
                ocr_scale = _choose_ocr_scale(
                    cap.get("origWidth", 0), cap.get("origHeight", 0), is_region=(region_bounds is not None),
                )
                ocr_res = self._ocr.recognize_png(orig_png, offset_xy=crop_origin, scale=ocr_scale)
                if not ocr_res.get("ok"):
                    _clear_coop_state()
                    return dict(ok=False, errorCode="ocr_unavailable", inputOccupied=False,
                                error=f"点前实时文字核对失败：{ocr_res.get('error')}")
                hits = _OCR.match_ocr_targets(ocr_res.get("lines") or [], anchor_text, region_bounds=region_bounds)
                if not hits:
                    _clear_coop_state()
                    return dict(
                        ok=False,
                        errorCode="stale_snapshot",
                        staleSnapshot=True,
                        inputOccupied=False,
                        visibleSample=[ln["text"] for ln in (ocr_res.get("lines") or [])[:16]],
                        error=f"点前复核发现当前画面已无文字「{anchor_text}」，旧坐标已作废，未执行点击。",
                    )
                best = hits[0]
                anchor_verified = best
                if relative_to_window:
                    for step in effective_steps:
                        if isinstance(step, dict) and str(step.get("action") or step.get("type") or "").lower() in {"click", "click_at", "double_click", "right_click"}:
                            step["x"], step["y"] = int(best["center"][0]), int(best["center"][1])
                            break

            # 真正下发 SendInput 前再次硬核验遮挡：即便切前台后仍被置顶弹窗遮挡，也绝不盲点
            live_occ = _check_steps_occlusion(start_idx)
            if live_occ is not None:
                _clear_coop_state()
                return live_occ

            orig_cursor = wt.POINT()
            has_orig_cursor = bool(restore_cursor and _user32.GetCursorPos(ctypes.byref(orig_cursor)))
            w_rect = _window_rect(hwnd) if (hwnd and relative_to_window) else [0, 0, 0, 0]

            # 协作或允许自动切前台模式下，若待执行步骤含键盘输入且目标尚未在前台，先礼貌切焦给目标窗
            if (cooperative or auto_foreground) and hwnd and start_idx < len(effective_steps):
                first_k = str((effective_steps[start_idx] or {}).get("action") or (effective_steps[start_idx] or {}).get("type") or "").lower()
                has_kb_step = any(
                    isinstance(st, dict)
                    and str(st.get("action") or st.get("type") or "").lower() in {"type_text", "keypress"}
                    for st in effective_steps[start_idx:]
                )
                if (first_k in {"type_text", "keypress"} or (auto_foreground and has_kb_step)) and int(_user32.GetForegroundWindow() or 0) != hwnd:
                    _COOP.activate_window_briefly(hwnd, user32=_user32, kernel32=_kernel32)

            def _xy(step: dict, kx: str = "x", ky: str = "y") -> tuple[int, int]:
                return int(w_rect[0] + int(step[kx])), int(w_rect[1] + int(step[ky]))

            abort_ev = threading.Event()
            abort_reason = ""
            # Windows 可能把用户的鼠标和 Esc 也标成注入事件。
            # 只忽略本次 SendInput 在 dwExtraInfo 中带回的标记。
            input_tag = (uuid.uuid4().int & 0xFFFFFFFF) or 1
            sent_any = False

            def stop(reason: str) -> None:
                nonlocal abort_reason
                if not abort_ev.is_set():
                    abort_reason = reason
                    abort_ev.set()

            def send_mouse(x: int, y: int, flags: int, wheel: int = 0) -> None:
                nonlocal sent_any
                if abort_ev.is_set() and not (flags & (MOUSEEVENTF_LEFTUP | MOUSEEVENTF_RIGHTUP)):
                    return
                vx = _user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
                vy = _user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
                vw = max(1, _user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
                vh = max(1, _user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
                nx = int(round((x - vx) * 65535.0 / max(1, vw - 1)))
                ny = int(round((y - vy) * 65535.0 / max(1, vh - 1)))
                inp = INPUT()
                inp.type = INPUT_MOUSE
                flags |= MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
                inp.u.mi = MOUSEINPUT(nx, ny, wheel & 0xFFFFFFFF, flags, 0, input_tag)
                sent_any = True
                if not _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)):
                    stop("input_failed")

            def _ensure_target_focused_for_keyboard() -> bool:
                """发送任何键盘按键前硬核验目标窗口已获得前台焦点（允许点击后短暂切换沉淀），杜绝误打字到其他应用。"""
                if not hwnd:
                    return True
                if int(_user32.GetForegroundWindow() or 0) == hwnd:
                    return True
                deadline_fg = time.monotonic() + 0.12
                while time.monotonic() < deadline_fg:
                    if abort_ev.is_set():
                        return False
                    if int(_user32.GetForegroundWindow() or 0) == hwnd:
                        return True
                    abort_ev.wait(0.015)
                if int(_user32.GetForegroundWindow() or 0) != hwnd:
                    stop("target_not_focused")
                    return False
                return True

            def send_key(vk: int, scan: int = 0, *, up: bool = False) -> bool:
                nonlocal sent_any
                inp = INPUT()
                inp.type = INPUT_KEYBOARD
                flags = KEYEVENTF_UNICODE if not vk else 0
                if up:
                    flags |= KEYEVENTF_KEYUP
                inp.u.ki = KEYBDINPUT(vk, scan, flags, 0, input_tag)
                # 系统键盘发往前台窗口。每次按下前复查，切窗后只允许释放已经按下的键。
                if not up:
                    if abort_ev.is_set():
                        return False
                    if hwnd and _user32.GetForegroundWindow() != hwnd:
                        stop("target_focus_lost")
                        return False
                sent_any = True
                if not _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)):
                    stop("input_failed")
                    return False
                return True

            hook_thread = None
            hook_tid = [0]
            hook_ready = threading.Event()

            if enable_physical_brake:
                def _hook_loop():
                    hook_tid[0] = _kernel32.GetCurrentThreadId()
                    HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)

                    def _mouse_cb(nCode, wParam, lParam):
                        if nCode >= 0 and lParam:
                            st = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                            if st.dwExtraInfo != input_tag:
                                if wParam in (WM_LBUTTONDOWN, WM_RBUTTONDOWN, WM_MBUTTONDOWN):
                                    stop("physical_mouse_click")
                                elif wParam == WM_MOUSEMOVE:
                                    stop("physical_mouse_move")
                        return _user32.CallNextHookEx(None, nCode, wParam, lParam)

                    def _kb_cb(nCode, wParam, lParam):
                        if nCode >= 0 and lParam:
                            st = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                            if st.dwExtraInfo != input_tag and wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                                stop("physical_key_esc" if st.vkCode == 0x1B else "physical_key_press")
                        return _user32.CallNextHookEx(None, nCode, wParam, lParam)

                    m_proc = HOOKPROC(_mouse_cb)
                    k_proc = HOOKPROC(_kb_cb)
                    hm = _user32.SetWindowsHookExW(WH_MOUSE_LL, m_proc, None, 0)
                    hk = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, k_proc, None, 0)
                    hook_ready.set()
                    msg = wt.MSG()
                    while _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                        _user32.TranslateMessage(ctypes.byref(msg))
                        _user32.DispatchMessageW(ctypes.byref(msg))
                    if hm:
                        _user32.UnhookWindowsHookEx(hm)
                    if hk:
                        _user32.UnhookWindowsHookEx(hk)

                hook_thread = threading.Thread(target=_hook_loop, daemon=True)
                hook_thread.start()
                hook_ready.wait(1.0)

            held_vks: list[int] = []
            held_mouse_up: int | None = None
            completed = start_idx
            current_idx = start_idx
            step_mutated = False
            partial_text_sent = False
            invalid_step_err: dict | None = None
            borrow_t0 = time.monotonic()

            try:
                for idx in range(start_idx, len(effective_steps)):
                    if abort_ev.is_set():
                        break
                    current_idx = idx
                    step_mutated = False
                    step = effective_steps[idx]
                    kind = str(step.get("action") or step.get("type") or "").lower()
                    if kind == "move":
                        x, y = _xy(step)
                        send_mouse(x, y, MOUSEEVENTF_MOVE)
                    elif kind in {"click", "click_at", "double_click", "right_click"}:
                        x, y = _xy(step)
                        down, up = (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP) if kind == "right_click" else (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP)
                        count = 2 if kind == "double_click" else 1
                        send_mouse(x, y, MOUSEEVENTF_MOVE)
                        for _ in range(count):
                            if abort_ev.is_set():
                                break
                            held_mouse_up = up
                            step_mutated = True
                            send_mouse(x, y, down)
                            abort_ev.wait(0.012 if cooperative else 0.02)
                            send_mouse(x, y, up)
                            held_mouse_up = None
                    elif kind == "drag":
                        x1, y1 = _xy(step, "from_x", "from_y") if "from_x" in step else (w_rect[0] + int(step["from"][0]), w_rect[1] + int(step["from"][1]))
                        x2, y2 = _xy(step, "to_x", "to_y") if "to_x" in step else (w_rect[0] + int(step["to"][0]), w_rect[1] + int(step["to"][1]))
                        send_mouse(x1, y1, MOUSEEVENTF_MOVE)
                        if abort_ev.is_set():
                            break
                        held_mouse_up = MOUSEEVENTF_LEFTUP
                        step_mutated = True
                        send_mouse(x1, y1, MOUSEEVENTF_LEFTDOWN)
                        segs = max(4, min(20, int(step.get("steps") or 8)))
                        for s_i in range(1, segs + 1):
                            if abort_ev.is_set():
                                break
                            ix = int(x1 + (x2 - x1) * s_i / segs)
                            iy = int(y1 + (y2 - y1) * s_i / segs)
                            send_mouse(ix, iy, MOUSEEVENTF_MOVE)
                            abort_ev.wait(0.015)
                        if abort_ev.is_set():
                            break
                        send_mouse(x2, y2, MOUSEEVENTF_LEFTUP)
                        held_mouse_up = None
                    elif kind == "scroll_at":
                        x, y = _xy(step)
                        delta = int(step.get("delta") or -120)
                        send_mouse(x, y, MOUSEEVENTF_MOVE)
                        if abort_ev.is_set():
                            break
                        # 给 Chromium/Electron/自绘列表短暂悬停命中时间，避免移入即滚导致事件被忽略
                        abort_ev.wait(0.028)
                        if abort_ev.is_set():
                            break
                        step_mutated = True
                        if abs(delta) > 240:
                            sign = 1 if delta > 0 else -1
                            rem = abs(delta)
                            ticks: list[int] = []
                            while rem > 0 and len(ticks) < 3:
                                chunk = min(240, rem)
                                ticks.append(sign * chunk)
                                rem -= chunk
                            if rem > 0:
                                ticks.append(sign * rem)
                            for t_i, t_delta in enumerate(ticks):
                                if abort_ev.is_set():
                                    break
                                send_mouse(x, y, MOUSEEVENTF_WHEEL, wheel=t_delta)
                                if t_i + 1 < len(ticks):
                                    abort_ev.wait(0.016)
                        else:
                            send_mouse(x, y, MOUSEEVENTF_WHEEL, wheel=delta)
                    elif kind == "type_text":
                        if not _ensure_target_focused_for_keyboard():
                            break
                        sent_chars = 0
                        for ch in str(step.get("text") or ""):
                            vk, scan = (0x0D, 0) if ch == "\n" else (0, ord(ch))
                            if not send_key(vk, scan):
                                break
                            sent_chars += 1
                            step_mutated = True
                            send_key(vk, scan, up=True)
                        if abort_ev.is_set() and sent_chars > 0:
                            partial_text_sent = True
                    elif kind == "keypress":
                        combo = [tok.strip().lower() for tok in str(step.get("key") or step.get("keys") or "").split("+") if tok.strip()]
                        vks = [VK_MAP[k] for k in combo if k in VK_MAP]
                        if not vks:
                            invalid_step_err = dict(ok=False, errorCode="unknown_key", completedStepIndex=completed,
                                                    error=f"未识别按键：{step.get('key') or step.get('keys')}")
                            break
                        if not _ensure_target_focused_for_keyboard():
                            break
                        for vk in vks:
                            if not send_key(vk):
                                break
                            step_mutated = True
                            held_vks.append(vk)
                        abort_ev.wait(0.015 if cooperative else 0.02)
                        while held_vks:
                            send_key(held_vks.pop(), up=True)
                    elif kind == "wait_ms":
                        ms = max(0, min(5000, int(step.get("ms") or 100)))
                        abort_ev.wait(ms / 1000.0)
                    else:
                        invalid_step_err = dict(ok=False, errorCode="unsupported_input_step", completedStepIndex=completed,
                                                error=f"不支持的键鼠动作：{kind}")
                        break
                    if not abort_ev.is_set():
                        completed = idx + 1
            finally:
                # 无论是否被物理中断，必须释放所有可能仍处于按下状态的虚拟键鼠，杜绝卡键
                if held_mouse_up is not None:
                    pt = wt.POINT()
                    _user32.GetCursorPos(ctypes.byref(pt))
                    send_mouse(pt.x, pt.y, held_mouse_up)
                for vk in reversed(held_vks):
                    send_key(vk, up=True)
                if hook_tid[0]:
                    _user32.PostThreadMessageW(hook_tid[0], WM_QUIT, 0, 0)
                if hook_thread:
                    hook_thread.join(timeout=0.5)
                total_borrow_ms += int(round((time.monotonic() - borrow_t0) * 1000))
                # 零拔河原则：用户晃动或点击鼠标打断时，绝不把光标反向拽回旧坐标
                user_moved_mouse = abort_ev.is_set() and abort_reason in {"physical_mouse_move", "physical_mouse_click"}
                if has_orig_cursor and not user_moved_mouse and (not abort_ev.is_set() or cooperative):
                    try:
                        if _user32.SetCursorPos(int(orig_cursor.x), int(orig_cursor.y)):
                            cursor_restored_any = True
                    except Exception:
                        pass
                # 仅在「原本焦在用户窗口、被本次动作临时切到目标窗」时才安全归还前台焦点
                if restore_focus and fg_before and fg_before != hwnd:
                    if _COOP.restore_foreground_window(fg_before, hwnd, user32=_user32, kernel32=_kernel32):
                        focus_restored_any = True
                if coop is not None and sent_any and not abort_ev.is_set():
                    coop.mark_synthetic_input_done()

            if invalid_step_err is not None:
                _clear_coop_state()
                return invalid_step_err

            if not abort_ev.is_set():
                if cooperative and emit_release:
                    self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored_any)
                elif not cooperative:
                    _clear_coop_state()
                return dict(
                    ok=True,
                    status="completed_by_host_input",
                    inputOccupied=True,
                    completedStepIndex=completed,
                    totalSteps=len(effective_steps),
                    **({"cursorRestored": True} if (cursor_restored_any or has_orig_cursor) else {}),
                    **({"focusRestored": True} if focus_restored_any else {}),
                    **({"cooperativeMode": True, "yieldCount": yield_count, "idleWaitMs": total_wait_ms,
                        "borrowDurationMs": total_borrow_ms, "noticed": noticed_any} if cooperative else {}),
                    **({"anchorVerified": anchor_verified} if anchor_verified else {}),
                )

            if abort_reason in {"target_focus_lost", "target_not_focused", "input_failed"}:
                if cooperative and emit_release:
                    self._emit_coop_released(hwnd, status_path, cancelled=False)
                else:
                    _clear_coop_state()
                return dict(
                    ok=False, status=abort_reason, errorCode=abort_reason,
                    inputOccupied=False, completedStepIndex=completed, totalSteps=len(effective_steps),
                    **({"cooperativeMode": True, "yieldCount": yield_count, "idleWaitMs": total_wait_ms} if cooperative else {}),
                    error=(
                        "目标窗口未能获得前台焦点，已中止键盘输入（未发送任何按键），避免误输入到其他应用。"
                        if abort_reason == "target_not_focused"
                        else (
                            "目标窗口已失去焦点，已停止输入。请核对已输入的内容。"
                            if abort_reason == "target_focus_lost"
                            else "Windows 未接受输入，已停止后续操作。请核对已完成的部分。"
                        )
                    ),
                )

            # 协作式让路 + 原地续跑：Esc 永远彻底中止；半句打字中断也不盲目续打；其余动作礼貌等用户空闲后接回
            can_auto_resume = (
                cooperative
                and coop is not None
                and abort_reason in {"physical_mouse_move", "physical_mouse_click", "physical_key_press"}
                and not partial_text_sent
                and yield_count < max(0, int(max_yields))
                and time.monotonic() < overall_deadline
            )
            if can_auto_resume:
                start_idx = (current_idx + 1) if step_mutated else current_idx
                if start_idx >= len(effective_steps):
                    if emit_release:
                        self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored_any)
                    return dict(
                        ok=True,
                        status="completed_by_host_input",
                        inputOccupied=True,
                        completedStepIndex=len(effective_steps),
                        totalSteps=len(effective_steps),
                        cooperativeMode=True,
                        yieldCount=yield_count,
                        idleWaitMs=total_wait_ms,
                        borrowDurationMs=total_borrow_ms,
                        noticed=noticed_any,
                        **({"cursorRestored": True} if cursor_restored_any else {}),
                        **({"focusRestored": True} if focus_restored_any else {}),
                        **({"anchorVerified": anchor_verified} if anchor_verified else {}),
                    )
                yield_count += 1
                required_idle_ms = (
                    max(int(typing_idle_ms), int(idle_wait_ms))
                    if abort_reason == "physical_key_press"
                    else max(0, int(idle_wait_ms))
                )
                self._emit_coop_status(hwnd, status_path, "yielding", "已让出 · 等你停手")
                continue

            if cooperative and emit_release:
                self._emit_coop_released(hwnd, status_path, cancelled=(abort_reason == "physical_key_esc"))
            else:
                _clear_coop_state()
            return dict(
                ok=False,
                status="reclaimed_by_user",
                errorCode="reclaimed_by_user",
                reclaimedByUser=True,
                reason=abort_reason,
                inputOccupied=False,
                completedStepIndex=completed,
                totalSteps=len(effective_steps),
                **({"cooperativeMode": True, "yieldCount": yield_count, "idleWaitMs": total_wait_ms,
                    "borrowDurationMs": total_borrow_ms, "noticed": noticed_any} if cooperative else {}),
                error="用户已收回键鼠，后续操作已停止。",
            )

    @staticmethod
    def _scroll_region_bucket(crop: list[int] | None, win_w: int, win_h: int = 0) -> str:
        """按窗口 2D 网格（left/center/right × top/bottom）隔离后台滚轮缓存，避免聊天区、公告区与成员栏互相污染。"""
        if isinstance(crop, (list, tuple)) and len(crop) == 4 and win_w > 0:
            cx = int(crop[0]) + max(1, int(crop[2])) / 2.0
            if cx < (win_w * 0.30):
                col = "left"
            elif cx < (win_w * 0.78):
                col = "center"
            else:
                col = "right"
            if win_h > 0:
                cy = int(crop[1]) + max(1, int(crop[3])) / 2.0
                row = "top" if cy < (win_h * 0.45) else "bottom"
                return f"{col}_{row}"
            return col
        return "full"

    # -------- 7. 按当前画面实时文字定位点击（自绘软件防偏移/防错点） --------
    def act_click_text(
        self,
        *,
        hwnd: int,
        text: str,
        action: str = "click_text",
        type_text: str = "",
        press_enter: bool = False,
        select_all: bool = False,
        region_bounds: list[int] | None = None,
        occurrence: int | None = None,
        exact: bool = False,
        snapshot_version: str = "",
        restore_cursor: bool = True,
        restore_focus: bool = False,
        cooperative: bool = False,
        auto_foreground: bool = False,
        check_occlusion: bool = False,
        verify_visual_change: bool = False,
        verify_settle_ms: int = 180,
        notice_ms: int | None = None,
        idle_wait_ms: int = _COOP.DEFAULT_MOUSE_IDLE_MS,
        typing_idle_ms: int = _COOP.DEFAULT_TYPING_IDLE_MS,
        max_wait_ms: int = _COOP.DEFAULT_MAX_WAIT_MS,
        max_yields: int = _COOP.DEFAULT_MAX_YIELDS,
        status_path: str = "",
        check_active_user_input: bool = True,
        enable_physical_brake: bool = True,
    ) -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        query = str(text or "").strip()
        if not query:
            return dict(ok=False, errorCode="invalid_arguments", error="click_text 需要指定要点击的当前画面文字 text")
        if not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法按画面文字点击")

        resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
        if resized_err is not None:
            return resized_err

        coop = self._get_coop() if cooperative else None
        text_to_type = str(type_text or "")
        has_text_input = bool(text_to_type or press_enter or select_all)
        target_title = _window_title(hwnd) if cooperative else ""
        required_idle_ms = max(0, int(idle_wait_ms))
        overall_deadline = time.monotonic() + max(0.5, float(max_wait_ms) / 1000.0)
        yield_count = 0
        total_wait_ms = 0
        noticed_any = False
        attempt = 0

        def _locate_live_text() -> tuple[dict | None, dict | None, dict, bytes, dict]:
            """纯后台抓帧 + OCR 定位目标文字（0 抢焦点、0 碰鼠标）；失败时首项返回错误回执。"""
            cap_i = self._capture_single_window_png(hwnd, region_bounds, zoom_scale=1.0, include_raw_png=True)
            if not cap_i.get("ok"):
                return cap_i, None, {}, b"", {}
            orig_i = cap_i.pop("_orig_png", b"")
            crop_origin = tuple(cap_i.get("cropOrigin") or [0, 0])
            ocr_scale = _choose_ocr_scale(
                cap_i.get("origWidth", 0), cap_i.get("origHeight", 0), is_region=(region_bounds is not None),
            )
            ocr_i = self._ocr.recognize_png(orig_i, offset_xy=crop_origin, scale=ocr_scale)
            if not ocr_i.get("ok"):
                return dict(ok=False, errorCode="ocr_unavailable", inputOccupied=False,
                            error=f"本地 OCR 不可用：{ocr_i.get('error')}"), None, cap_i, orig_i, ocr_i
            lines_i = ocr_i.get("lines") or []
            hits_i = _OCR.match_ocr_targets(lines_i, query, region_bounds=region_bounds, exact=exact)
            if not hits_i:
                closest = _OCR.suggest_ocr_candidates(lines_i, query, region_bounds=region_bounds, limit=6)
                return dict(
                    ok=False,
                    errorCode="text_not_found",
                    inputOccupied=False,
                    ocrElapsedMs=ocr_i.get("elapsedMs", 0),
                    visibleSample=[ln["text"] for ln in lines_i[:20]],
                    **({"closestCandidates": closest} if closest else {}),
                    error=f"当前实时画面未找到文字「{query}」，未执行点击。可改用画面中 OCR 实际识别到的短词（见 closestCandidates/visibleSample）。",
                ), None, cap_i, orig_i, ocr_i
            if occurrence is None:
                if len(hits_i) > 1 and (hits_i[0]["score"] - hits_i[1]["score"] < 8.0):
                    same_spot = (
                        abs(hits_i[0]["center"][0] - hits_i[1]["center"][0]) <= 24
                        and abs(hits_i[0]["center"][1] - hits_i[1]["center"][1]) <= 12
                    )
                    if not same_spot:
                        return dict(
                            ok=False,
                            errorCode="text_ambiguous",
                            inputOccupied=False,
                            candidates=[
                                dict(index=i, text=h["text"], matchedText=h["matchedText"], bounds=h["bounds"], center=h["center"])
                                for i, h in enumerate(hits_i[:8])
                            ],
                            error=f"当前画面找到多处「{query}」，请通过 region_bounds 或 occurrence（从 0 开始）明确指定目标。",
                        ), None, cap_i, orig_i, ocr_i
                chosen_i = hits_i[0]
            else:
                idx_i = int(occurrence)
                if idx_i < 0 or idx_i >= len(hits_i):
                    return dict(
                        ok=False,
                        errorCode="occurrence_out_of_range",
                        inputOccupied=False,
                        candidateCount=len(hits_i),
                        candidates=[
                            dict(index=i, text=h["text"], matchedText=h["matchedText"], bounds=h["bounds"], center=h["center"])
                            for i, h in enumerate(hits_i[:8])
                        ],
                        error=f"occurrence={idx_i} 超出范围，当前画面共找到 {len(hits_i)} 处「{query}」。",
                    ), None, cap_i, orig_i, ocr_i
                chosen_i = hits_i[idx_i]
            return None, chosen_i, cap_i, orig_i, ocr_i

        while True:
            # 阶段 1：先在后台完成抓帧与 OCR 匹配（文字找不到/有歧义时直接返回，绝不白切前台或弹倒计时）
            loc_err, chosen, cap, orig_png, ocr_res = _locate_live_text()
            if loc_err is not None:
                self._emit_coop_status(hwnd, status_path, "cleared", "")
                return loc_err
            assert chosen is not None

            cx, cy = int(chosen["center"][0]), int(chosen["center"][1])
            w_pre = _window_rect(hwnd)
            # 先探测当前落点是否已直接暴露（若仅被自家监看小窗挡住会自动让位；若未允许自动切前台且仍被遮挡则直接 0 碰鼠标拒点）
            pre_occ = self._check_point_occlusion(hwnd, w_pre[0] + cx, w_pre[1] + cy) if check_occlusion else None
            if pre_occ is not None and not (cooperative and auto_foreground):
                self._emit_coop_status(hwnd, status_path, "cleared", "")
                return pre_occ

            cur_fg_pre = int(_user32.GetForegroundWindow() or 0) if has_text_input else 0
            need_fg_now = bool(
                cooperative
                and auto_foreground
                and (pre_occ is not None or (has_text_input and cur_fg_pre != int(hwnd)))
            )
            first_notice_ms = 0
            if cooperative and coop is not None and attempt == 0:
                if notice_ms is not None:
                    first_notice_ms = max(0, int(notice_ms))
                elif need_fg_now or coop.needs_pre_notice():
                    first_notice_ms = _COOP.DEFAULT_NOTICE_MS

            slot_waited_ms = 0
            if cooperative and coop is not None and check_active_user_input:
                rem_wait_ms = max(50, int((overall_deadline - time.monotonic()) * 1000))
                slot = coop.wait_for_slot(
                    required_idle_ms=required_idle_ms,
                    notice_ms=(first_notice_ms if attempt == 0 else 0),
                    max_wait_ms=rem_wait_ms,
                    on_progress=lambda stg, lbl, prog: self._emit_coop_status(hwnd, status_path, stg, lbl, progress=prog),
                    target_title=target_title,
                    will_take_foreground=need_fg_now,
                )
                slot_waited_ms = int(slot.get("waitedMs") or 0)
                total_wait_ms += slot_waited_ms
                noticed_any = noticed_any or bool(slot.get("noticed"))
                if not slot.get("ok"):
                    reason = str(slot.get("reason") or "user_busy_timeout")
                    self._emit_coop_released(hwnd, status_path, cancelled=(reason == "physical_key_esc"))
                    return dict(
                        ok=False,
                        status="reclaimed_by_user",
                        errorCode="reclaimed_by_user",
                        reclaimedByUser=True,
                        reason=reason,
                        inputOccupied=False,
                        cooperativeMode=True,
                        yieldCount=yield_count,
                        idleWaitMs=total_wait_ms,
                        noticed=noticed_any,
                        error=("用户按下 Esc 取消了点击。" if reason == "physical_key_esc" else "用户持续操作中，已让出键鼠。"),
                    )
                if not _user32.IsWindow(hwnd):
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
                if _user32.IsIconic(hwnd):
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法按画面文字点击")
                resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
                if resized_err is not None:
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return resized_err

            attempt += 1
            fg_orig = int(_user32.GetForegroundWindow() or 0) if (restore_focus or cooperative or auto_foreground) else 0
            if cooperative:
                t_short = target_title[:10].strip()
                self._emit_coop_status(
                    hwnd,
                    status_path,
                    "borrowing",
                    f"{t_short} 前台操作中" if t_short else "前台操作中",
                )
            brought_fg = False
            focus_restored = False

            def _restore_user_fg() -> bool:
                nonlocal focus_restored
                if restore_focus and fg_orig and fg_orig != int(hwnd):
                    if _COOP.restore_foreground_window(fg_orig, hwnd, user32=_user32, kernel32=_kernel32):
                        focus_restored = True
                return focus_restored

            if need_fg_now and fg_orig != int(hwnd):
                brought_fg = bool(_COOP.activate_window_briefly(hwnd, user32=_user32, kernel32=_kernel32))
                settle_end = time.monotonic() + 0.15
                while time.monotonic() < settle_end:
                    if coop is not None and coop.is_escape_pressed():
                        _restore_user_fg()
                        self._emit_coop_released(hwnd, status_path, cancelled=True, focus_restored=focus_restored)
                        return dict(
                            ok=False,
                            status="reclaimed_by_user",
                            errorCode="reclaimed_by_user",
                            reclaimedByUser=True,
                            reason="physical_key_esc",
                            inputOccupied=False,
                            cooperativeMode=True,
                            yieldCount=yield_count,
                            idleWaitMs=total_wait_ms,
                            noticed=noticed_any,
                            **({"focusRestored": True} if focus_restored else {}),
                            error="用户按下 Esc 取消了点击，键鼠已交还给你。",
                        )
                    time.sleep(0.015)

            # 若倒计时等待或切前台耗时 > 0，动手前再刷新一次实时 OCR 坐标，防止列表滚动偏移
            if slot_waited_ms >= 250 or brought_fg:
                loc_err2, chosen2, cap2, orig_png2, ocr_res2 = _locate_live_text()
                if loc_err2 is not None:
                    _restore_user_fg()
                    if cooperative:
                        self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored)
                    else:
                        self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return loc_err2
                assert chosen2 is not None
                chosen, cap, orig_png, ocr_res = chosen2, cap2, orig_png2, ocr_res2
                cx, cy = int(chosen["center"][0]), int(chosen["center"][1])

            click_kind = {
                "click_text": "click_at",
                "double_click_text": "double_click",
                "right_click_text": "right_click",
            }.get(str(action or "").lower(), "click_at")
            w_pre = _window_rect(hwnd)
            if check_occlusion:
                occ_err = self._check_point_occlusion(hwnd, w_pre[0] + cx, w_pre[1] + cy)
                if occ_err is not None:
                    _restore_user_fg()
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return occ_err

            before_verify_png = b""
            before_verify_hash = ""
            if verify_visual_change:
                if region_bounds is None and orig_png:
                    before_verify_png = orig_png
                    before_verify_hash = str(cap.get("frameHash") or _OCR.compute_frame_hash(orig_png))
                else:
                    full_before = self._capture_single_window_png(hwnd, None, zoom_scale=1.0, include_raw_png=True)
                    if full_before.get("ok"):
                        before_verify_png = full_before.pop("_orig_png", b"")
                        before_verify_hash = str(full_before.get("frameHash") or "")

            click_steps: list[dict] = [{"action": click_kind, "x": cx, "y": cy}]
            if has_text_input:
                click_steps.append({"action": "wait_ms", "ms": 120})
                if select_all:
                    click_steps.append({"action": "keypress", "key": "ctrl+a"})
                if text_to_type:
                    click_steps.append({"action": "type_text", "text": text_to_type})
                if press_enter:
                    click_steps.append({"action": "keypress", "key": "enter"})

            act_kwargs = dict(
                hwnd=hwnd,
                steps=click_steps,
                relative_to_window=True,
                check_active_user_input=(False if cooperative else check_active_user_input),
                enable_physical_brake=enable_physical_brake,
                restore_cursor=restore_cursor,
            )
            if check_occlusion:
                act_kwargs["check_occlusion"] = True
            if cooperative:
                act_kwargs.update(
                    # 前台归还由 act_click_text 统一按 fg_orig（切窗前用户的真实前台）精准归还
                    restore_focus=False,
                    cooperative=True,
                    auto_foreground=False,
                    emit_release=False,
                    notice_ms=0,
                    max_yields=0,
                    status_path=status_path,
                )
            act_res = self.act_input(**act_kwargs)
            if not act_res.get("ok"):
                reason = str(act_res.get("reason") or "")
                # 协作点击中途被用户动鼠/按键打断：不直接盲点旧坐标，而是等用户空闲后重新实时 OCR 定位再点
                if (
                    cooperative
                    and act_res.get("reclaimedByUser")
                    and reason in {"physical_mouse_move", "physical_mouse_click", "physical_key_press"}
                    and yield_count < max(0, int(max_yields))
                    and time.monotonic() < overall_deadline
                ):
                    yield_count += 1
                    required_idle_ms = (
                        max(int(typing_idle_ms), int(idle_wait_ms))
                        if reason == "physical_key_press"
                        else max(0, int(idle_wait_ms))
                    )
                    self._emit_coop_status(hwnd, status_path, "yielding", "已让出 · 等你停手")
                    continue
                if reason == "physical_key_esc":
                    _restore_user_fg()
                if cooperative:
                    self._emit_coop_released(hwnd, status_path, cancelled=(reason == "physical_key_esc"), focus_restored=focus_restored)
                else:
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                return act_res

            # 给目标窗口短暂消化点击/输入消息后，自动把用户原本正在使用的前台窗口归还回去（若用户已切去第三窗则绝不打断）
            if restore_focus and fg_orig and fg_orig != int(hwnd):
                time.sleep(0.12 if has_text_input else 0.06)
                _restore_user_fg()
            if act_res.get("focusRestored"):
                focus_restored = True

            verify_meta: dict = {}
            if verify_visual_change and before_verify_png:
                rem_verify_ms = max(40, int(verify_settle_ms) - (60 if focus_restored else 0))
                time.sleep(max(0.04, min(0.8, float(rem_verify_ms) / 1000.0)))
                after_cap = self._capture_single_window_png(hwnd, None, zoom_scale=1.0, include_raw_png=True)
                if after_cap.get("ok"):
                    after_png = after_cap.pop("_orig_png", b"")
                    after_hash = str(after_cap.get("frameHash") or "")
                    hash_dist = _OCR.frame_hash_distance(after_hash, before_verify_hash)
                    pixel_ratio = _OCR.compute_pixel_change_ratio(before_verify_png, after_png)
                    changed = (hash_dist > 1) or (pixel_ratio >= 0.0006)
                    verify_meta = dict(
                        screenChanged=changed,
                        frameHashDistance=hash_dist,
                        pixelChangeRatio=round(pixel_ratio, 5),
                    )
                    if not changed:
                        if cooperative:
                            self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored)
                        w_rect = _window_rect(hwnd)
                        bx, by, bw, bh = chosen["bounds"]
                        dead_out = dict(
                            act_res,
                            ok=False,
                            status="click_no_visual_change",
                            errorCode="click_no_effect",
                            liveVerified=False,
                            broughtToForeground=brought_fg,
                            targetExposedAtClick=True,
                            **({"focusRestored": True} if focus_restored else {}),
                            matchedText=chosen["matchedText"],
                            lineText=chosen["text"],
                            relativeBounds=chosen["bounds"],
                            relativeCenter=[cx, cy],
                            elementBounds=[w_rect[0] + bx, w_rect[1] + by, bw, bh],
                            pointerXY=[w_rect[0] + cx, w_rect[1] + cy],
                            windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w_rect[2], h=w_rect[3]),
                            ocrElapsedMs=ocr_res.get("elapsedMs", 0),
                            **verify_meta,
                            error=(
                                f"已对「{query}」所在位置执行点击，但目标窗口画面未发生任何变化"
                                "（可能该项已处于选中态、不可点击，或点击未能命中微信内容区）。请勿宣称已切换成功，请重新观测核实。"
                            ),
                        )
                        if cooperative:
                            dead_out.update(
                                cooperativeMode=True,
                                yieldCount=yield_count + int(act_res.get("yieldCount") or 0),
                                idleWaitMs=total_wait_ms + int(act_res.get("idleWaitMs") or 0),
                                noticed=noticed_any or bool(act_res.get("noticed")),
                            )
                        return dead_out

            if cooperative:
                self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored)
            w_rect = _window_rect(hwnd)
            bx, by, bw, bh = chosen["bounds"]
            out = dict(
                act_res,
                status=("clicked_and_typed_live_text" if has_text_input else "clicked_live_text"),
                liveVerified=True,
                broughtToForeground=brought_fg,
                targetExposedAtClick=True,
                **({"focusRestored": True} if focus_restored else {}),
                **({"typedText": text_to_type} if text_to_type else {}),
                **({"pressedEnter": True} if press_enter else {}),
                **({"selectedAll": True} if select_all else {}),
                matchedText=chosen["matchedText"],
                lineText=chosen["text"],
                relativeBounds=chosen["bounds"],
                relativeCenter=[cx, cy],
                elementBounds=[w_rect[0] + bx, w_rect[1] + by, bw, bh],
                pointerXY=[w_rect[0] + cx, w_rect[1] + cy],
                windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w_rect[2], h=w_rect[3]),
                ocrElapsedMs=ocr_res.get("elapsedMs", 0),
                **verify_meta,
            )
            if cooperative:
                out.update(
                    cooperativeMode=True,
                    yieldCount=yield_count + int(act_res.get("yieldCount") or 0),
                    idleWaitMs=total_wait_ms + int(act_res.get("idleWaitMs") or 0),
                    noticed=noticed_any or bool(act_res.get("noticed")),
                )
            return out

    # -------- 8. 长聊天/自绘列表按页滚动并自动去重拼接 --------
    def act_scroll_read(
        self,
        *,
        hwnd: int,
        direction: str = "up",
        pages: int = 3,
        region_bounds: list[int] | None = None,
        element_id: str = "",
        snapshot_version: str = "",
        wheel_delta: int | None = None,
        settle_ms: int = 260,
        restore_cursor: bool = True,
        restore_focus: bool = False,
        cooperative: bool = False,
        auto_foreground: bool = False,
        check_occlusion: bool = True,
        try_background_wheel: bool = False,
        try_keyboard_fallback: bool = True,
        notice_ms: int | None = None,
        idle_wait_ms: int = _COOP.DEFAULT_MOUSE_IDLE_MS,
        typing_idle_ms: int = _COOP.DEFAULT_TYPING_IDLE_MS,
        max_wait_ms: int = _COOP.DEFAULT_MAX_WAIT_MS,
        max_yields: int = _COOP.DEFAULT_MAX_YIELDS,
        status_path: str = "",
        check_active_user_input: bool = True,
        enable_physical_brake: bool = True,
    ) -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        if not _user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法滚动读取")

        dir_l = "down" if str(direction or "up").strip().lower() == "down" else "up"
        max_pages = max(1, min(6, int(pages or 3)))
        wait_ms = max(80, min(1200, int(settle_ms or 260)))
        w_rect = _window_rect(hwnd)
        w, h = w_rect[2], w_rect[3]
        if w <= 0 or h <= 0:
            return dict(ok=False, errorCode="empty_window_size", error="目标窗口尺寸为空")

        eff_region = region_bounds
        resolved_from_element = False
        if not (isinstance(eff_region, (list, tuple)) and len(eff_region) == 4) and element_id:
            snap_el = None
            snaps = getattr(self, "_snapshots", None) or {}
            if snapshot_version and snapshot_version in snaps:
                snap_el = (snaps.get(snapshot_version) or {}).get("controls", {}).get(element_id)
            if not snap_el:
                for snap in reversed(list(snaps.values())):
                    if snap.get("hwnd") == hwnd and element_id in (snap.get("controls") or {}):
                        snap_el = snap["controls"][element_id]
                        break
            if snap_el and isinstance(snap_el.get("bounds"), (list, tuple)) and len(snap_el["bounds"]) == 4:
                eb = snap_el["bounds"]
                rx0 = max(0, min(w - 4, int(eb[0]) - w_rect[0]))
                ry0 = max(0, min(h - 4, int(eb[1]) - w_rect[1]))
                rw0 = max(4, min(w - rx0, int(eb[2])))
                rh0 = max(4, min(h - ry0, int(eb[3])))
                eff_region = [rx0, ry0, rw0, rh0]
                resolved_from_element = True

        if isinstance(eff_region, (list, tuple)) and len(eff_region) == 4:
            rx, ry, rw, rh = [int(v) for v in eff_region]
            sx = max(4, min(w - 4, rx + max(1, rw) // 2))
            sy = max(4, min(h - 4, ry + max(1, rh) // 2))
            crop = [rx, ry, rw, rh]
        else:
            sx, sy = w // 2, h // 2
            crop = None

        region_bucket = self._scroll_region_bucket(crop, w, h)
        bg_key = (int(hwnd), region_bucket, dir_l)
        is_chromium_win = _is_chromium_window(_window_class(hwnd), "")
        mag = abs(int(wheel_delta)) if wheel_delta else (600 if is_chromium_win else 480)
        delta = mag if dir_l == "up" else -mag
        ocr_scale = _choose_ocr_scale(
            (crop[2] if crop else w), (crop[3] if crop else h), is_region=(crop is not None),
        )
        bg_supported_keys = getattr(self, "_bg_wheel_supported_keys", None)
        known_bg_wheel_key = bool(isinstance(bg_supported_keys, set) and bg_key in bg_supported_keys)

        page_texts: list[list[str]] = []
        all_page_ocr_lines: list[dict] = []
        prev_ocr_lines: list[dict] = []
        prev_hash = ""
        prev_png = b""
        any_frame_moved = False
        reached_boundary = False
        reclaimed = False
        reclaimed_reason = ""
        last_cap: dict | None = None
        bg_wheel_mode: bool | None = None
        kb_page_mode = False
        kb_fallback_tried = False
        used_host_input = False
        attempted_methods: list[str] = []
        fallback_skipped_reason = ""
        total_yields = 0
        total_wait_ms = 0
        total_borrow_ms = 0
        noticed_any = False
        focus_restored_scroll = False
        fg_orig_scroll = int(_user32.GetForegroundWindow() or 0) if (restore_focus or cooperative) else 0
        coop = self._get_coop() if cooperative else None

        def _record_attempt(method_name: str) -> None:
            if method_name and method_name not in attempted_methods:
                attempted_methods.append(method_name)

        def _sleep_settle(ms: int) -> bool:
            """页面滚动后等待渲染稳定（光标与焦点已归还）；仅按 Esc 中止。"""
            end_at = time.monotonic() + max(0.05, ms / 1000.0)
            while time.monotonic() < end_at:
                if coop is not None and coop.is_escape_pressed():
                    return False
                time.sleep(0.025)
            return True

        def _frame_unchanged(cur_h: str, cur_png: bytes, ref_h: str, ref_png: bytes) -> bool:
            if not ref_h:
                return False
            hdist = _OCR.frame_hash_distance(cur_h, ref_h)
            if hdist > 2:
                return False
            if ref_png and cur_png:
                pratio = _OCR.compute_pixel_change_ratio(ref_png, cur_png)
                if pratio >= 0.0025:
                    return False
            return True

        def _run_host_scroll_step(step_dict: dict, *, first_step: bool) -> dict:
            nonlocal total_yields, total_wait_ms, total_borrow_ms, noticed_any, focus_restored_scroll
            if cooperative:
                s_res = self.act_input(
                    hwnd=hwnd,
                    steps=[step_dict],
                    relative_to_window=True,
                    check_active_user_input=check_active_user_input,
                    enable_physical_brake=enable_physical_brake,
                    restore_cursor=restore_cursor,
                    # 多页连续滚动期间保持目标窗聚焦，避免逐页反复切回前台闪烁；结束或中断时在 finally 统一归还
                    restore_focus=False,
                    cooperative=True,
                    auto_foreground=auto_foreground,
                    check_occlusion=check_occlusion,
                    emit_release=False,
                    notice_ms=(notice_ms if first_step else 0),
                    idle_wait_ms=idle_wait_ms,
                    typing_idle_ms=typing_idle_ms,
                    max_wait_ms=max_wait_ms,
                    max_yields=max_yields,
                    status_path=status_path,
                )
                total_yields += int(s_res.get("yieldCount") or 0)
                total_wait_ms += int(s_res.get("idleWaitMs") or 0)
                total_borrow_ms += int(s_res.get("borrowDurationMs") or 0)
                noticed_any = noticed_any or bool(s_res.get("noticed"))
                focus_restored_scroll = focus_restored_scroll or bool(s_res.get("focusRestored"))
                return s_res
            return self.act_input(
                hwnd=hwnd,
                steps=[step_dict, {"action": "wait_ms", "ms": wait_ms}],
                relative_to_window=True,
                check_active_user_input=(check_active_user_input and first_step),
                enable_physical_brake=enable_physical_brake,
                restore_cursor=restore_cursor,
                check_occlusion=check_occlusion,
            )

        try:
            for step_idx in range(max_pages + 1):
                cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
                if not cap.get("ok"):
                    if not page_texts:
                        return cap
                    break
                last_cap = cap
                cur_hash = cap.get("frameHash", "")
                orig_png = cap.pop("_orig_png", b"")
                crop_origin = tuple(cap.get("cropOrigin") or [0, 0])
                pixel_unchanged = (step_idx > 0) and _frame_unchanged(cur_hash, orig_png, prev_hash, prev_png)
                precomputed_ocr: dict | None = None
                step_unchanged = pixel_unchanged

                # 即使像素有变化，也要用 OCR 文本增量/纵向位移校验，防止聊天区 GIF 动图或闪烁光标骗过帧差分
                if step_idx > 0 and not pixel_unchanged:
                    precomputed_ocr = self._ocr.recognize_png(orig_png, offset_xy=crop_origin, scale=ocr_scale)
                    if precomputed_ocr.get("ok") and hasattr(_OCR, "ocr_scroll_moved"):
                        ocr_moved = _OCR.ocr_scroll_moved(prev_ocr_lines, precomputed_ocr.get("lines") or [])
                        if ocr_moved is False:
                            step_unchanged = True

                if step_idx > 0 and step_unchanged:
                    # 首步滚轮完全未动（或仅有动图原地播放）：先尝试键盘 PageUp/PageDown 兜底
                    if (
                        step_idx == 1
                        and not any_frame_moved
                        and not kb_fallback_tried
                        and try_keyboard_fallback
                        and used_host_input
                        and not reclaimed
                    ):
                        kb_fallback_tried = True
                        _record_attempt("keyboard_page")
                        page_key = "pageup" if dir_l == "up" else "pagedown"
                        kb_res = _run_host_scroll_step({"action": "keypress", "key": page_key}, first_step=False)
                        if not kb_res.get("ok"):
                            if kb_res.get("reclaimedByUser"):
                                reclaimed = True
                                reclaimed_reason = str(kb_res.get("reason") or "")
                            break
                        if cooperative and not _sleep_settle(wait_ms):
                            reclaimed = True
                            reclaimed_reason = "physical_key_esc"
                            break
                        kb_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
                        if kb_cap.get("ok"):
                            kb_orig_png = kb_cap.pop("_orig_png", b"")
                            kb_hash = kb_cap.get("frameHash", "")
                            kb_origin = tuple(kb_cap.get("cropOrigin") or [0, 0])
                            kb_pixel_unchanged = _frame_unchanged(kb_hash, kb_orig_png, prev_hash, prev_png)
                            kb_ocr = None
                            kb_unchanged = kb_pixel_unchanged
                            if not kb_pixel_unchanged:
                                kb_ocr = self._ocr.recognize_png(kb_orig_png, offset_xy=kb_origin, scale=ocr_scale)
                                if kb_ocr.get("ok") and hasattr(_OCR, "ocr_scroll_moved"):
                                    if _OCR.ocr_scroll_moved(prev_ocr_lines, kb_ocr.get("lines") or []) is False:
                                        kb_unchanged = True
                            if not kb_unchanged:
                                kb_page_mode = True
                                any_frame_moved = True
                                cap = kb_cap
                                last_cap = kb_cap
                                cur_hash = kb_hash
                                orig_png = kb_orig_png
                                crop_origin = kb_origin
                                precomputed_ocr = kb_ocr
                            else:
                                break
                        else:
                            break
                    else:
                        if any_frame_moved:
                            reached_boundary = True
                        break
                if step_idx > 0:
                    any_frame_moved = True
                prev_hash = cur_hash
                prev_png = orig_png
                ocr_res = precomputed_ocr if precomputed_ocr is not None else self._ocr.recognize_png(orig_png, offset_xy=crop_origin, scale=ocr_scale)
                if not ocr_res.get("ok"):
                    if not page_texts:
                        return dict(ok=False, errorCode="ocr_unavailable", inputOccupied=False,
                                    error=f"分页读取 OCR 失败：{ocr_res.get('error')}")
                    break
                ocr_lines_page = ocr_res.get("lines") or []
                prev_ocr_lines = ocr_lines_page
                page_texts.append([ln["text"] for ln in ocr_lines_page])
                all_page_ocr_lines.extend(ocr_lines_page)

                if step_idx >= max_pages:
                    break

                # 第一层：纯后台 WM_MOUSEWHEEL 试探（0 抢鼠标、0 抢焦点；对像素变化必须经 OCR 位移复核，防 GIF 动图误导）
                if try_background_wheel and not kb_page_mode and bg_wheel_mode is not False:
                    _record_attempt("background_wheel")
                    self._show_background_hud(hwnd, "后台操作中", ttl_sec=6.0)
                    w_now = _window_rect(hwnd)
                    sent_bg = _COOP.send_background_wheel(hwnd, w_now[0] + sx, w_now[1] + sy, delta, user32=_user32)
                    if sent_bg:
                        if not _sleep_settle(wait_ms):
                            reclaimed = True
                            reclaimed_reason = "physical_key_esc"
                            break
                        if bg_wheel_mode is True:
                            continue
                        probe_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
                        probe_png = probe_cap.pop("_orig_png", b"") if isinstance(probe_cap, dict) else b""
                        probe_hdist = (
                            _OCR.frame_hash_distance(probe_cap.get("frameHash", ""), prev_hash)
                            if probe_cap.get("ok")
                            else 0
                        )
                        probe_pratio = (
                            _OCR.compute_pixel_change_ratio(orig_png, probe_png)
                            if probe_cap.get("ok")
                            else 0.0
                        )
                        if is_chromium_win:
                            probe_changed = bool(probe_cap.get("ok") and (probe_hdist >= 3 or probe_pratio >= 0.015))
                        else:
                            probe_changed = bool(probe_cap.get("ok") and (probe_hdist > 1 or probe_pratio >= 0.0012))
                        if probe_changed and probe_png and hasattr(_OCR, "ocr_scroll_moved"):
                            probe_origin = tuple(probe_cap.get("cropOrigin") or [0, 0])
                            probe_ocr = self._ocr.recognize_png(probe_png, offset_xy=probe_origin, scale=ocr_scale)
                            if probe_ocr.get("ok"):
                                if _OCR.ocr_scroll_moved(prev_ocr_lines, probe_ocr.get("lines") or []) is False:
                                    # 仅动图/局部图标闪烁，文字行与位置纹丝未动 -> 拒绝误判后台滚轮生效
                                    probe_changed = False
                        if probe_changed:
                            bg_wheel_mode = True
                            if isinstance(bg_supported_keys, set) and not is_chromium_win:
                                bg_supported_keys.add(bg_key)
                            continue
                        # 仅对已验证支持的原生非 Chromium 控件允许跳过抢真鼠标；Chromium/Electron 永远回退尝试 flash_borrow
                        if known_bg_wheel_key and not is_chromium_win:
                            bg_wheel_mode = True
                            fallback_skipped_reason = "known_bg_wheel_no_change"
                            break
                        bg_wheel_mode = False
                    else:
                        bg_wheel_mode = False

                # 第二层：协作式闪借滚轮或键盘翻页（中途被用户打断自动让路并归还前台）
                used_host_input = True
                if kb_page_mode:
                    _record_attempt("keyboard_page")
                    next_step = {"action": "keypress", "key": ("pageup" if dir_l == "up" else "pagedown")}
                else:
                    _record_attempt("flash_borrow")
                    next_step = {"action": "scroll_at", "x": sx, "y": sy, "delta": delta}
                scroll_res = _run_host_scroll_step(next_step, first_step=(step_idx == 0))
                if scroll_res.get("ok") and cooperative:
                    if not _sleep_settle(wait_ms):
                        reclaimed = True
                        reclaimed_reason = "physical_key_esc"
                        break
                if not scroll_res.get("ok"):
                    if scroll_res.get("reclaimedByUser"):
                        reclaimed = True
                        reclaimed_reason = str(scroll_res.get("reason") or "")
                        break
                    if not page_texts:
                        return scroll_res
                    break
        finally:
            if used_host_input and cooperative:
                if restore_focus and fg_orig_scroll and fg_orig_scroll != int(hwnd) and not focus_restored_scroll:
                    if _COOP.restore_foreground_window(fg_orig_scroll, hwnd, user32=_user32, kernel32=_kernel32):
                        focus_restored_scroll = True
                self._emit_coop_released(
                    hwnd,
                    status_path,
                    cancelled=(reclaimed and reclaimed_reason == "physical_key_esc"),
                    focus_restored=focus_restored_scroll,
                )
            elif status_path:
                _COOP.write_coop_status(status_path, None)

        stitched = _OCR.stitch_scroll_pages(page_texts, direction=dir_l)
        new_pages_after_first = sum(
            1 for ps in stitched["pageSummaries"][1:] if not ps.get("duplicatePage")
        )
        screen_changed = bool(any_frame_moved or new_pages_after_first > 0)
        scroll_no_effect = bool((not reclaimed) and (not screen_changed))
        if (
            not reached_boundary
            and screen_changed
            and stitched["pageSummaries"]
            and stitched["pageSummaries"][-1]["duplicatePage"]
        ):
            reached_boundary = True
        # 强不变量：本轮若未产生任何真实翻页，绝不允许同时宣称 reachedBoundary=True
        if scroll_no_effect:
            reached_boundary = False
        unexpanded_items = (
            _OCR.detect_unexpanded_items(all_page_ocr_lines)
            if hasattr(_OCR, "detect_unexpanded_items")
            else []
        )
        title = _window_title(hwnd)
        if scroll_no_effect:
            scroll_method = "none"
        elif kb_page_mode:
            scroll_method = "keyboard_page"
        elif bg_wheel_mode is True and not used_host_input:
            scroll_method = "background_wheel"
        else:
            scroll_method = "flash_borrow"

        method_labels = {
            "background_wheel": "后台滚轮",
            "flash_borrow": "前台闪借滚轮",
            "keyboard_page": "翻页键",
        }
        tried_desc = " → ".join(method_labels.get(m, m) for m in attempted_methods) if attempted_methods else "滚动"
        scroll_notice = (
            f"本次滚动（已尝试：{tried_desc}）未引起文字位移或新内容出现：无法区分「已触顶/触底」还是「该区域未响应滚动」。"
            "请勿宣称已翻页或已读完全部历史；可调整 region_bounds / element_id 指向可滚动列表中部，或直接点击画面中的跳转提示（如「N条新消息」）。"
        )
        return dict(
            ok=not reclaimed,
            status="reclaimed_by_user" if reclaimed else "scroll_read_completed",
            **({"errorCode": "reclaimed_by_user", "reclaimedByUser": True, "reason": reclaimed_reason,
                "error": "用户已收回键鼠，以下为中止前已去重读取的内容。"} if reclaimed else {}),
            inputOccupied=bool(used_host_input),
            scrollMethod=scroll_method,
            attemptedScrollMethods=attempted_methods,
            **({"fallbackSkippedReason": fallback_skipped_reason} if fallback_skipped_reason else {}),
            **({"resolvedRegionBounds": crop, "elementBounds": [w_rect[0] + crop[0], w_rect[1] + crop[1], crop[2], crop[3]]} if resolved_from_element and crop else {}),
            screenChanged=screen_changed,
            scrollEffective=screen_changed,
            **({"scrollNoEffect": True, "scrollNotice": scroll_notice} if scroll_no_effect else {}),
            **({"cooperativeMode": True, "yieldCount": total_yields, "idleWaitMs": total_wait_ms,
                "borrowDurationMs": total_borrow_ms, "noticed": noticed_any,
                **({"focusRestored": True} if focus_restored_scroll else {})} if cooperative else {}),
            title=title,
            direction=dir_l,
            pagesProcessed=stitched["pagesProcessed"],
            totalUniqueLines=stitched["totalUniqueLines"],
            duplicatePages=stitched["duplicatePages"],
            reachedBoundary=reached_boundary,
            pageSummaries=stitched["pageSummaries"],
            stitchedText=stitched["stitchedText"][:16000],
            **({
                "unexpandedItems": unexpanded_items,
                "unexpandedNotice": (
                    f"滚动读取期间检测到 {len(unexpanded_items)} 处带文本/标签的未展开项（opened=false，坐标均为窗口相对坐标）；"
                    "纯视觉动图/图片表情无文字标签，仍需结合窗口截图核对。未点开前请明确告知用户「仅看到存在、未读取内部内容」。"
                ),
            } if unexpanded_items else {}),
            visualOnlyNotice=_VISUAL_ONLY_NOTICE,
            windowBounds=(last_cap["windowBounds"] if last_cap else dict(x=w_rect[0], y=w_rect[1], w=w, h=h)),
            pointerXY=[w_rect[0] + sx, w_rect[1] + sy],
        )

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
        if method == "observe_window":
            return self.observe_window(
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
    engine = DesktopHelperEngine()
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                if req.get("method") == "shutdown":
                    sys.stdout.write(json.dumps({"id": req.get("id"), "result": {"ok": True}}) + "\n")
                    sys.stdout.flush()
                    break
                res = engine.dispatch(req)
                sys.stdout.write(json.dumps({"id": req.get("id"), "result": res}, ensure_ascii=False) + "\n")
                sys.stdout.flush()
            except Exception as exc:
                sys.stdout.write(json.dumps({"id": None, "result": {"ok": False, "errorCode": "helper_exception", "error": str(exc)}}, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        engine.close()
    return 0


def _run_loopback_server(port_file: str, token: str) -> int:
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
        while not stop_event.is_set():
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
    parser.add_argument("--token", default="", help="per-run shared secret token")
    args = parser.parse_args(argv)
    if args.loopback_server:
        if not args.port_file or not args.token:
            sys.stderr.write("loopback-server requires --port-file and --token\n")
            return 2
        return _run_loopback_server(args.port_file, args.token)
    return _run_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
