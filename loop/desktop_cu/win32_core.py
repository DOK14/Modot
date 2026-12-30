#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows 原生 Win32 / COM / UIA 常量、结构体、剪贴板中文粘贴与窗口可见性基础层（零第三方依赖）。"""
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
import re
import struct
import sys
import threading
import time
import uuid
import zlib

try:
    from .. import desktop_ocr as _OCR
except ImportError:
    import desktop_ocr as _OCR
try:
    from .. import desktop_coop as _COOP
except ImportError:
    import desktop_coop as _COOP
try:
    from .. import desktop_cursor as _CURSOR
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
ES_PASSWORD = 0x0020
ES_READONLY = 0x0800
WM_SETTEXT = 0x000C
WM_GETTEXT = 0x000D
WM_GETTEXTLENGTH = 0x000E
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
WS_POPUP = 0x80000000
CF_TEXT = 1
CF_BITMAP = 2
CF_METAFILEPICT = 3
CF_SYLK = 4
CF_DIF = 5
CF_TIFF = 6
CF_OEMTEXT = 7
CF_DIB = 8
CF_PALETTE = 9
CF_PENDATA = 10
CF_RIFF = 11
CF_WAVE = 12
CF_UNICODETEXT = 13
CF_ENHMETAFILE = 14
CF_HDROP = 15
CF_LOCALE = 16
CF_DIBV5 = 17
CF_OWNERDISPLAY = 0x0080
CF_DSPTEXT = 0x0081
CF_DSPBITMAP = 0x0082
CF_DSPMETAFILEPICT = 0x0083
CF_DSPENHMETAFILE = 0x008E
CF_PRIVATEFIRST = 0x0200
CF_PRIVATELAST = 0x02FF
CF_GDIOBJFIRST = 0x0300
CF_GDIOBJLAST = 0x03FF
GMEM_MOVEABLE = 0x0002

CLIPBOARD_MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
CLIPBOARD_PRIVACY_FORMAT_EXCLUDE_MONITOR = "ExcludeClipboardContentFromMonitorProcessing"
CLIPBOARD_PRIVACY_FORMAT_HISTORY = "CanIncludeInClipboardHistory"
CLIPBOARD_PRIVACY_FORMAT_CLOUD = "CanUploadToCloudClipboard"
CLIPBOARD_PASTE_MIN_SETTLE_SEC = 0.12
CLIPBOARD_PASTE_LONG_SETTLE_SEC = 0.18
CLIPBOARD_PASTE_MAX_WAIT_SEC = 0.60
CLIPBOARD_PASTE_POLL_SEC = 0.02

_CLIPBOARD_NON_HGLOBAL_FORMATS = frozenset({
    CF_BITMAP,
    CF_METAFILEPICT,
    CF_PALETTE,
    CF_ENHMETAFILE,
    CF_OWNERDISPLAY,
    CF_DSPBITMAP,
    CF_DSPMETAFILEPICT,
    CF_DSPENHMETAFILE,
})

TERMINAL_WINDOW_CLASSES = frozenset({
    "consolewindowclass",
    "cascadia_hosting_window_class",
    "windowsterminal",
    "mintty",
    "putty",
    "virtualconsoleclass",
    "virtualconsoleclassghost",
    "conemu",
    "conemu64",
    "alacritty",
    "org.wezfurlong.wezterm",
    "wezterm",
    "hyper",
    "kitty",
    "mobaxterm",
    "console_2_main",
})

_TERMINAL_CLASS_PREFIXES = (
    "cascadia_hosting_window",
    "virtualconsoleclass",
    "conemu",
    "org.wezfurlong.wezterm",
    "mintty",
    "alacritty",
    "putty",
)

STANDARD_EDIT_CLASSES = frozenset({
    "edit",
    "richedit",
    "richedit20a",
    "richedit20w",
    "richedit50w",
    "richeditd2dpt",
    "msftedit",
})
_RICH_EDIT_CLASSES = frozenset({
    "richedit",
    "richedit20a",
    "richedit20w",
    "richedit50w",
    "richeditd2dpt",
    "msftedit",
})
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
UIA_TEXT_PATTERN_ID = 10014
UIA_TOGGLE_PATTERN_ID = 10015

# UIA Property IDs（用于 CacheRequest 批量取属性与条件查找）
UIA_RUNTIME_ID_PROPERTY_ID = 30000
UIA_BOUNDING_RECTANGLE_PROPERTY_ID = 30001
UIA_CONTROL_TYPE_PROPERTY_ID = 30003
UIA_NAME_PROPERTY_ID = 30005
UIA_IS_ENABLED_PROPERTY_ID = 30010
UIA_AUTOMATION_ID_PROPERTY_ID = 30011
UIA_IS_OFFSCREEN_PROPERTY_ID = 30022
UIA_IS_EXPAND_COLLAPSE_PATTERN_AVAILABLE_PROPERTY_ID = 30028
UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID = 30031
UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID = 30036
UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID = 30037
UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID = 30041
UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID = 30043
UIA_VALUE_VALUE_PROPERTY_ID = 30045
UIA_EXPAND_COLLAPSE_STATE_PROPERTY_ID = 30070
UIA_SELECTION_ITEM_IS_SELECTED_PROPERTY_ID = 30079
UIA_TOGGLE_STATE_PROPERTY_ID = 30086

# UIA TreeScope 常量
UIA_TREESCOPE_ELEMENT = 1
UIA_TREESCOPE_CHILDREN = 2
UIA_TREESCOPE_ELEMENT_AND_CHILDREN = 3
UIA_TREESCOPE_DESCENDANTS = 4
UIA_TREESCOPE_SUBTREE = 7

# COM VARIANT 类型常量
VT_EMPTY = 0
VT_I4 = 3
VT_BSTR = 8
VT_BOOL = 11
VT_ARRAY = 0x2000

UIA_TOGGLE_STATES = {0: "off", 1: "on", 2: "indeterminate"}
UIA_EXPAND_COLLAPSE_STATES = {0: "collapsed", 1: "expanded", 2: "partially_expanded", 3: "leaf_node"}

UIA_BATCH_PATTERN_AVAIL_PROPS = (
    ("Invoke", UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID),
    ("SelectionItem", UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID),
    ("Value", UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID),
    ("Toggle", UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID),
    ("ExpandCollapse", UIA_IS_EXPAND_COLLAPSE_PATTERN_AVAILABLE_PROPERTY_ID),
    ("Scroll", UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID),
)

UIA_BATCH_CACHE_PROPERTY_IDS = (
    UIA_RUNTIME_ID_PROPERTY_ID,
    UIA_BOUNDING_RECTANGLE_PROPERTY_ID,
    UIA_CONTROL_TYPE_PROPERTY_ID,
    UIA_NAME_PROPERTY_ID,
    UIA_IS_ENABLED_PROPERTY_ID,
    UIA_AUTOMATION_ID_PROPERTY_ID,
    UIA_IS_OFFSCREEN_PROPERTY_ID,
    UIA_IS_EXPAND_COLLAPSE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_INVOKE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_SELECTION_ITEM_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_SCROLL_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_TOGGLE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_IS_VALUE_PATTERN_AVAILABLE_PROPERTY_ID,
    UIA_VALUE_VALUE_PROPERTY_ID,
)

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
UIA_ROLE_TO_CONTROL_TYPE = {v: k for k, v in UIA_CONTROL_TYPES.items()}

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
    IID_TEXT = _guid("32EBA289-3583-42C9-9C59-3B6D9A1E9B6A")
    IID_TEXT_RANGE = _guid("A543CC6A-F4AE-494B-8239-C814481187A8")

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

    class _VARIANT_UNION(ctypes.Union):
        _fields_ = [
            ("boolVal", ctypes.c_short),
            ("lVal", wt.LONG),
            ("bstrVal", ctypes.c_void_p),
            ("parray", ctypes.c_void_p),
            ("punkVal", ctypes.c_void_p),
            ("_pad", ctypes.c_void_p * 2),
        ]

    class VARIANT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("vt", wt.WORD),
            ("wReserved1", wt.WORD),
            ("wReserved2", wt.WORD),
            ("wReserved3", wt.WORD),
            ("u", _VARIANT_UNION),
        ]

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
    _oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
    _oleaut32.VariantClear.restype = ctypes.c_long
    _oleaut32.SafeArrayCreateVector.argtypes = [wt.WORD, wt.LONG, wt.ULONG]
    _oleaut32.SafeArrayCreateVector.restype = ctypes.c_void_p
    _oleaut32.SafeArrayPutElement.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LONG), ctypes.c_void_p]
    _oleaut32.SafeArrayPutElement.restype = ctypes.c_long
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
    _user32.OpenClipboard.argtypes = [wt.HWND]
    _user32.OpenClipboard.restype = wt.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wt.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wt.BOOL
    _user32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
    _user32.IsClipboardFormatAvailable.restype = wt.BOOL
    _user32.GetClipboardData.argtypes = [wt.UINT]
    _user32.GetClipboardData.restype = wt.HANDLE
    _user32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    _user32.SetClipboardData.restype = wt.HANDLE
    _user32.EnumClipboardFormats.argtypes = [wt.UINT]
    _user32.EnumClipboardFormats.restype = wt.UINT
    _user32.RegisterClipboardFormatW.argtypes = [wt.LPCWSTR]
    _user32.RegisterClipboardFormatW.restype = wt.UINT
    _user32.GetClipboardSequenceNumber.argtypes = []
    _user32.GetClipboardSequenceNumber.restype = wt.DWORD
    _user32.GetOpenClipboardWindow.argtypes = []
    _user32.GetOpenClipboardWindow.restype = wt.HWND
    _user32.GetGUIThreadInfo.argtypes = [wt.DWORD, ctypes.POINTER(GUITHREADINFO)]
    _user32.GetGUIThreadInfo.restype = wt.BOOL
    _kernel32.GlobalAlloc.argtypes = [wt.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wt.HGLOBAL
    _kernel32.GlobalSize.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalSize.restype = ctypes.c_size_t
    _kernel32.GlobalLock.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wt.BOOL
    _kernel32.GlobalFree.argtypes = [wt.HGLOBAL]
    _kernel32.GlobalFree.restype = wt.HGLOBAL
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


def safearray_to_int_list(sa_ptr, *, destroy: bool = False) -> list[int]:
    """将一维 VT_I4 SAFEARRAY 解码为 Python int 列表（用于 RuntimeId 批量缓存与查询）。"""
    if not IS_WINDOWS:
        return []
    val_ptr = sa_ptr.value if isinstance(sa_ptr, ctypes.c_void_p) else int(sa_ptr or 0)
    if not val_ptr:
        return []
    sa = ctypes.c_void_p(val_ptr)
    try:
        lb, ub = wt.LONG(), wt.LONG()
        if _oleaut32.SafeArrayGetLBound(sa, 1, ctypes.byref(lb)) != 0:
            return []
        if _oleaut32.SafeArrayGetUBound(sa, 1, ctypes.byref(ub)) != 0:
            return []
        out: list[int] = []
        for idx in range(lb.value, ub.value + 1):
            i_idx = wt.LONG(idx)
            val = ctypes.c_int(0)
            if _oleaut32.SafeArrayGetElement(sa, ctypes.byref(i_idx), ctypes.byref(val)) == 0:
                out.append(int(val.value))
        return out
    except Exception:
        return []
    finally:
        if destroy:
            try:
                _oleaut32.SafeArrayDestroy(sa)
            except Exception:
                pass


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


def _native_control(window: int, element: int, *, vtbl_call=None) -> tuple[int, str]:
    """返回本次定位到的原生控件句柄和类名。网页等虚拟控件没有独立子窗口。"""
    vcall = vtbl_call if vtbl_call is not None else _vtbl_call
    handle = wt.HWND()
    # IUIAutomationElement::get_CurrentNativeWindowHandle
    hr = vcall(element, 36, ctypes.c_long, [ctypes.POINTER(wt.HWND)], ctypes.byref(handle))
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


def _read_back_value(
    pattern: int,
    expected: str,
    *,
    chromium: bool,
    vtbl_call=None,
    bstr_to_str=None,
) -> str | None:
    """Chromium 先接受填写，稍后才更新辅助功能树。只重读原控件，不重发填写。"""
    vcall = vtbl_call if vtbl_call is not None else _vtbl_call
    b2s = bstr_to_str if bstr_to_str is not None else _bstr_to_str
    deadline = time.monotonic() + (1.0 if chromium else 0)
    while True:
        vb = ctypes.c_void_p()
        hr = vcall(pattern, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vb))
        if hr != 0:
            return None
        actual = b2s(vb.value)
        if actual == expected or time.monotonic() >= deadline:
            return actual
        time.sleep(0.02)


def read_back_text_pattern(
    text_pattern: int,
    expected: str,
    *,
    chromium: bool = False,
    max_chars: int = 65536,
    vtbl_call=None,
    bstr_to_str=None,
    com_release=None,
) -> str | None:
    """通过 IUIAutomationTextPattern::DocumentRange::GetText 非破坏性读回文本。"""
    vcall = vtbl_call if vtbl_call is not None else _vtbl_call
    b2s = bstr_to_str if bstr_to_str is not None else _bstr_to_str
    rel = com_release if com_release is not None else _com_release
    deadline = time.monotonic() + (0.4 if chromium else 0.0)
    exp_norm = str(expected or "").replace("\r\n", "\n").replace("\r", "\n")
    while True:
        rng_ptr = ctypes.c_void_p()
        hr = vcall(text_pattern, 7, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(rng_ptr))
        if hr != 0 or not rng_ptr.value:
            return None
        try:
            vb = ctypes.c_void_p()
            hr_t = vcall(
                rng_ptr.value,
                12,
                ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                int(max_chars),
                ctypes.byref(vb),
            )
            if hr_t != 0:
                return None
            actual = b2s(vb.value)
        finally:
            rel(rng_ptr)
        act_norm = actual.replace("\r\n", "\n").replace("\r", "\n")
        if act_norm == exp_norm or time.monotonic() >= deadline:
            return actual
        time.sleep(0.02)


def _window_class_u32(hwnd: int, user32=None, *, class_getter=None) -> str:
    if not hwnd:
        return ""
    if class_getter is not None:
        try:
            return str(class_getter(hwnd) or "")
        except Exception:
            return ""
    if not IS_WINDOWS and user32 is None:
        return ""
    u32 = user32 if user32 is not None else _user32
    try:
        buf = ctypes.create_unicode_buffer(256)
        u32.GetClassNameW(hwnd, buf, len(buf))
        return buf.value
    except Exception:
        return ""


def _focused_child_hwnd(hwnd: int, user32=None) -> int:
    """查询目标窗口所在线程的焦点子窗口句柄（无需 AttachThreadInput）。"""
    if not hwnd or (not IS_WINDOWS and user32 is None):
        return 0
    u32 = user32 if user32 is not None else _user32
    try:
        pid = wt.DWORD(0)
        tid = u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not isinstance(tid, int) or isinstance(tid, bool) or tid <= 0:
            return 0
        gti = GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(GUITHREADINFO)
        ok = u32.GetGUIThreadInfo(tid, ctypes.byref(gti))
        if not isinstance(ok, int) or isinstance(ok, bool) or not ok:
            return 0
        focus_h = int(gti.hwndFocus or 0)
        if not focus_h:
            return 0
        if focus_h == int(hwnd):
            return focus_h
        is_child = u32.IsChild(hwnd, focus_h)
        if isinstance(is_child, int) and not isinstance(is_child, bool) and is_child:
            return focus_h
        root_h = u32.GetAncestor(focus_h, GA_ROOT)
        if isinstance(root_h, int) and not isinstance(root_h, bool) and int(root_h) == int(hwnd):
            return focus_h
        return 0
    except Exception:
        return 0


def is_terminal_class(class_name: str) -> bool:
    """判断窗口类名（不区分大小写）是否属于终端/控制台窗口。"""
    cls_l = str(class_name or "").strip().casefold()
    if not cls_l:
        return False
    if cls_l in TERMINAL_WINDOW_CLASSES:
        return True
    return any(cls_l.startswith(pfx) for pfx in _TERMINAL_CLASS_PREFIXES)


def is_terminal_window(hwnd: int, user32=None, *, class_getter=None) -> tuple[bool, str]:
    """检查目标窗口、顶层根窗口及线程焦点子窗口是否为终端/控制台类窗口。"""
    if not hwnd:
        return False, ""
    u32 = user32 if user32 is not None else (_user32 if IS_WINDOWS else None)
    candidates: list[int] = [int(hwnd)]
    if u32 is not None:
        try:
            root_raw = u32.GetAncestor(hwnd, GA_ROOT)
            if isinstance(root_raw, int) and not isinstance(root_raw, bool) and root_raw > 0 and int(root_raw) not in candidates:
                candidates.append(int(root_raw))
        except Exception:
            pass
        focus_h = _focused_child_hwnd(hwnd, user32=u32)
        if focus_h and focus_h not in candidates:
            candidates.append(focus_h)

    primary_cls = ""
    for idx, cand in enumerate(candidates):
        cls = _window_class_u32(cand, user32=u32, class_getter=class_getter)
        if idx == 0:
            primary_cls = cls
        if is_terminal_class(cls):
            return True, cls
    return False, primary_cls


def read_edit_control_text(hwnd: int, user32=None, *, class_getter=None) -> str | None:
    """对标准 Win32 Edit/RichEdit 焦点控件用 WM_GETTEXT 安全读回（不触碰剪贴板与按键）。"""
    if not hwnd or (not IS_WINDOWS and user32 is None):
        return None
    u32 = user32 if user32 is not None else _user32
    candidates: list[int] = []
    focus_h = _focused_child_hwnd(hwnd, user32=u32)
    if focus_h:
        candidates.append(focus_h)
    if int(hwnd) not in candidates:
        candidates.append(int(hwnd))

    ctrl = 0
    ctrl_cls_l = ""
    for cand in candidates:
        cls_l = _window_class_u32(cand, user32=u32, class_getter=class_getter).strip().casefold()
        if cls_l in STANDARD_EDIT_CLASSES:
            ctrl = cand
            ctrl_cls_l = cls_l
            break
    if not ctrl:
        return None

    try:
        style = u32.GetWindowLongW(ctrl, GWL_STYLE)
        if isinstance(style, int) and not isinstance(style, bool) and (style & ES_PASSWORD):
            return None
    except Exception:
        pass

    try:
        res_len = ctypes.c_size_t(0)
        ok_len = u32.SendMessageTimeoutW(
            ctrl, WM_GETTEXTLENGTH, 0, 0, SMTO_ABORTIFHUNG, 250, ctypes.byref(res_len),
        )
        if not isinstance(ok_len, int) or isinstance(ok_len, bool) or not ok_len:
            return None
        char_len = min(262144, max(0, int(res_len.value)))
        if char_len == 0:
            return ""
        buf = ctypes.create_unicode_buffer(char_len + 2)
        res_copy = ctypes.c_size_t(0)
        ok_txt = u32.SendMessageTimeoutW(
            ctrl, WM_GETTEXT, char_len + 1, ctypes.addressof(buf), SMTO_ABORTIFHUNG, 250, ctypes.byref(res_copy),
        )
        if not isinstance(ok_txt, int) or isinstance(ok_txt, bool) or not ok_txt:
            return None
        text = buf.value
        if ctrl_cls_l in _RICH_EDIT_CLASSES and text.endswith("\r"):
            try:
                mode_res = ctypes.c_size_t(0)
                ok_mode = u32.SendMessageTimeoutW(
                    ctrl, EM_GETTEXTMODE, 0, 0, SMTO_ABORTIFHUNG, 150, ctypes.byref(mode_res),
                )
                if isinstance(ok_mode, int) and not isinstance(ok_mode, bool) and ok_mode and (int(mode_res.value) & TM_RICHTEXT):
                    text = text.removesuffix("\r")
            except Exception:
                pass
        return text
    except Exception:
        return None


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


def _should_use_paste(text: str, input_method: str = "auto") -> bool:
    """决定文本输入走剪贴板粘贴还是逐键 Unicode 发送（中文/多行/长文本默认粘贴防自绘输入框吃字）。"""
    txt = str(text or "")
    if not txt:
        return False
    mode = str(input_method or "auto").strip().lower()
    if mode == "paste":
        return True
    if mode == "keys":
        return False
    return bool(len(txt) >= 2 and (any(ord(c) > 127 for c in txt) or "\n" in txt or "\r" in txt or len(txt) >= 24))


def _utf16_code_units(text: str) -> list[int]:
    """将任意 Unicode 字符串拆成 UTF-16LE 16 位码元列表，确保非 BMP 表情符号代理对不截断。"""
    raw = str(text or "").encode("utf-16-le")
    if not raw:
        return []
    return list(struct.unpack(f"<{len(raw) // 2}H", raw))


def _clipboard_open_retry(user32, retries: int = 5, delay: float = 0.015) -> bool:
    for i in range(max(1, int(retries))):
        try:
            if user32.OpenClipboard(None):
                return True
        except Exception:
            return False
        if i + 1 < retries:
            time.sleep(delay)
    return False


def is_hglobal_clipboard_format(fmt: int) -> bool:
    """判断剪贴板格式是否使用可安全 GlobalSize/GlobalLock 复制的 HGLOBAL 内存句柄。"""
    if not isinstance(fmt, int) or isinstance(fmt, bool) or fmt <= 0:
        return False
    if fmt in _CLIPBOARD_NON_HGLOBAL_FORMATS:
        return False
    if CF_PRIVATEFIRST <= fmt <= CF_PRIVATELAST:
        return False
    if CF_GDIOBJFIRST <= fmt <= CF_GDIOBJLAST:
        return False
    return True


def clipboard_sequence_number(user32=None) -> int | None:
    """读取 Windows 剪贴板序列号（不可用或为未配置 Mock 时返回 None）。"""
    if not IS_WINDOWS and user32 is None:
        return None
    u32 = user32 if user32 is not None else _user32
    fn = getattr(u32, "GetClipboardSequenceNumber", None)
    if fn is None:
        return None
    try:
        seq = fn()
        if isinstance(seq, int) and not isinstance(seq, bool):
            return int(seq)
    except Exception:
        pass
    return None


def clipboard_open_window(user32=None) -> int:
    """返回当前持有剪贴板打开锁的窗口句柄（空闲或不可用返回 0）。"""
    if not IS_WINDOWS and user32 is None:
        return 0
    u32 = user32 if user32 is not None else _user32
    fn = getattr(u32, "GetOpenClipboardWindow", None)
    if fn is None:
        return 0
    try:
        owner = fn()
        if isinstance(owner, int) and not isinstance(owner, bool):
            return int(owner)
    except Exception:
        pass
    return 0


def _register_clipboard_format(u32, name: str) -> int:
    fn = getattr(u32, "RegisterClipboardFormatW", None)
    if fn is None:
        return 0
    try:
        fmt = fn(name)
        if isinstance(fmt, int) and not isinstance(fmt, bool) and fmt > 0:
            return int(fmt)
    except Exception:
        pass
    return 0


def _clipboard_write_hglobal(u32, k32, fmt: int, raw: bytes) -> bool:
    """分配 GMEM_MOVEABLE 块、写入原始字节并交由 SetClipboardData 接管所有权。"""
    size = len(raw)
    alloc_size = max(1, size)
    hmem = k32.GlobalAlloc(GMEM_MOVEABLE, alloc_size)
    if not hmem:
        return False
    ptr = k32.GlobalLock(hmem)
    if not ptr:
        k32.GlobalFree(hmem)
        return False
    try:
        if size > 0:
            ctypes.memmove(ptr, raw, size)
        else:
            ctypes.memset(ptr, 0, 1)
    finally:
        k32.GlobalUnlock(hmem)
    if not u32.SetClipboardData(int(fmt), hmem):
        k32.GlobalFree(hmem)
        return False
    return True


def _clipboard_write_privacy_markers(u32, k32) -> dict[str, int]:
    """在剪贴板已打开时写入 Windows 隐私标记，防止粘贴内容进入剪贴板历史、云同步或第三方监听。"""
    written: dict[str, int] = {}
    dword_zero = struct.pack("<I", 0)
    for fmt_name, payload in (
        (CLIPBOARD_PRIVACY_FORMAT_EXCLUDE_MONITOR, dword_zero),
        (CLIPBOARD_PRIVACY_FORMAT_HISTORY, dword_zero),
        (CLIPBOARD_PRIVACY_FORMAT_CLOUD, dword_zero),
    ):
        fmt_id = _register_clipboard_format(u32, fmt_name)
        if fmt_id and _clipboard_write_hglobal(u32, k32, fmt_id, payload):
            written[fmt_name] = fmt_id
    return written


def clipboard_backup(
    user32=None,
    kernel32=None,
    *,
    max_bytes: int = CLIPBOARD_MAX_SNAPSHOT_BYTES,
    retries: int = 5,
    delay: float = 0.015,
) -> dict | None:
    """全格式备份 Windows 剪贴板中的全部 HGLOBAL 格式（Unicode/ANSI/DIB/DIBV5/HDROP/RTF/HTML/自定义格式）。

    安全跳过非 HGLOBAL/GDI 句柄（CF_BITMAP/CF_ENHMETAFILE/CF_PALETTE/CF_METAFILEPICT 等）
    及延迟渲染失败或空句柄，并按 `max_bytes`（默认 32 MiB）限制快照内存上限避免 OOM。
    """
    if not IS_WINDOWS and user32 is None:
        return None
    u32 = user32 if user32 is not None else _user32
    k32 = kernel32 if kernel32 is not None else _kernel32
    cap = max(0, int(max_bytes))
    if not _clipboard_open_retry(u32, retries=retries, delay=delay):
        return None
    formats: list[tuple[int, bytes]] = []
    skipped: list[int] = []
    total_bytes = 0
    truncated = False
    try:
        seq = clipboard_sequence_number(u32)
        seen: set[int] = set()
        fmt = 0
        for _ in range(256):
            try:
                nxt = u32.EnumClipboardFormats(fmt)
            except Exception:
                break
            if not isinstance(nxt, int) or isinstance(nxt, bool) or nxt <= 0:
                break
            fmt = int(nxt)
            if fmt in seen:
                break
            seen.add(fmt)
            if not is_hglobal_clipboard_format(fmt):
                skipped.append(fmt)
                continue
            try:
                handle = u32.GetClipboardData(fmt)
            except Exception:
                skipped.append(fmt)
                continue
            if not handle:
                skipped.append(fmt)
                continue
            try:
                size = k32.GlobalSize(handle)
            except Exception:
                skipped.append(fmt)
                continue
            if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
                skipped.append(fmt)
                continue
            if size > cap or (total_bytes + size) > cap:
                truncated = True
                skipped.append(fmt)
                continue
            ptr = None
            try:
                ptr = k32.GlobalLock(handle)
                if not ptr:
                    skipped.append(fmt)
                    continue
                data = ctypes.string_at(ptr, size)
            except Exception:
                skipped.append(fmt)
                continue
            finally:
                if ptr:
                    try:
                        k32.GlobalUnlock(handle)
                    except Exception:
                        pass
            formats.append((fmt, data))
            total_bytes += len(data)
        return {
            "formats": formats,
            "totalBytes": total_bytes,
            "skippedFormats": skipped,
            "truncated": truncated,
            "sequenceNumber": seq,
        }
    except Exception:
        return None
    finally:
        try:
            u32.CloseClipboard()
        except Exception:
            pass


def clipboard_restore(
    snapshot: dict | None,
    user32=None,
    kernel32=None,
    *,
    expected_seq: int | None = None,
    retries: int = 10,
    delay: float = 0.025,
) -> dict:
    """将 `clipboard_backup` 捕获的全部格式原样还原到 Windows 剪贴板。

    若传入 `expected_seq` 且当前剪贴板序列号已变化（说明用户或其他应用刚复制了新内容），
    则立即放弃还原，绝不覆盖外部新内容。
    """
    if (not IS_WINDOWS and user32 is None) or not isinstance(snapshot, dict):
        return dict(ok=False, restored=False, abortedReason="invalid_snapshot", restoredCount=0, failedFormats=[])
    u32 = user32 if user32 is not None else _user32
    k32 = kernel32 if kernel32 is not None else _kernel32

    if expected_seq is not None:
        cur_seq = clipboard_sequence_number(u32)
        if cur_seq is not None and cur_seq != expected_seq:
            return dict(
                ok=True,
                restored=False,
                abortedReason="clipboard_changed_externally",
                restoredCount=0,
                failedFormats=[],
                expectedSequence=expected_seq,
                currentSequence=cur_seq,
            )

    if not _clipboard_open_retry(u32, retries=retries, delay=delay):
        return dict(ok=False, restored=False, abortedReason="clipboard_open_failed", restoredCount=0, failedFormats=[])

    try:
        if expected_seq is not None:
            cur_seq = clipboard_sequence_number(u32)
            if cur_seq is not None and cur_seq != expected_seq:
                return dict(ok=True, restored=False, abortedReason="clipboard_changed_externally",
                            restoredCount=0, failedFormats=[], expectedSequence=expected_seq, currentSequence=cur_seq)

        if not u32.EmptyClipboard():
            return dict(ok=False, restored=False, abortedReason="empty_clipboard_failed", restoredCount=0, failedFormats=[])

        formats = snapshot.get("formats") or []
        restored_count = 0
        failed_formats: list[int] = []
        for fmt, raw in formats:
            if not isinstance(raw, (bytes, bytearray)):
                failed_formats.append(int(fmt))
                continue
            if _clipboard_write_hglobal(u32, k32, int(fmt), bytes(raw)):
                restored_count += 1
            else:
                failed_formats.append(int(fmt))
        return dict(
            ok=(len(failed_formats) == 0),
            restored=True,
            abortedReason="",
            restoredCount=restored_count,
            failedFormats=failed_formats,
        )
    except Exception:
        return dict(ok=False, restored=False, abortedReason="restore_exception", restoredCount=0, failedFormats=[])
    finally:
        try:
            u32.CloseClipboard()
        except Exception:
            pass


def clipboard_wait_after_paste(
    written_seq: int | None,
    *,
    user32=None,
    abort_ev: threading.Event | None = None,
    min_wait_sec: float = CLIPBOARD_PASTE_MIN_SETTLE_SEC,
    max_wait_sec: float = CLIPBOARD_PASTE_MAX_WAIT_SEC,
    poll_sec: float = CLIPBOARD_PASTE_POLL_SEC,
) -> dict:
    """在发送 Ctrl+V 后安全等待目标应用读取完毕再还原剪贴板，同时监听剪贴板锁与外部变更。"""
    u32 = user32 if user32 is not None else (_user32 if IS_WINDOWS else None)
    t0 = time.monotonic()
    min_w = max(0.0, float(min_wait_sec))
    max_w = max(min_w, float(max_wait_sec))
    min_deadline = t0 + min_w
    max_deadline = t0 + max_w
    step = max(0.005, float(poll_sec))
    saw_lock = False
    external_change = False
    aborted = False

    def _sleep(sec: float) -> bool:
        if sec <= 0:
            return bool(abort_ev is not None and abort_ev.is_set())
        if abort_ev is not None:
            return bool(abort_ev.wait(sec))
        time.sleep(sec)
        return False

    while True:
        if abort_ev is not None and abort_ev.is_set():
            aborted = True
            break
        if written_seq is not None and u32 is not None:
            cur_seq = clipboard_sequence_number(u32)
            if cur_seq is not None and cur_seq != written_seq:
                external_change = True
                break
        owner = clipboard_open_window(u32) if u32 is not None else 0
        now = time.monotonic()
        if owner:
            saw_lock = True
            if now >= max_deadline:
                break
            if _sleep(min(step, max_deadline - now)):
                aborted = True
                break
            continue
        if now >= min_deadline:
            break
        if _sleep(min(step, min_deadline - now)):
            aborted = True
            break

    return {
        "elapsedMs": int(round((time.monotonic() - t0) * 1000)),
        "sawClipboardLock": saw_lock,
        "externalChange": external_change,
        "aborted": aborted,
    }


def _clipboard_get_text(user32=None, kernel32=None) -> str | None:
    """安全读取 Windows 剪贴板中的 Unicode 文本（读取失败或非文本返回 None）。"""
    if not IS_WINDOWS and user32 is None:
        return None
    u32 = user32 if user32 is not None else _user32
    k32 = kernel32 if kernel32 is not None else _kernel32
    if not _clipboard_open_retry(u32):
        return None
    try:
        if not u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        handle = u32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = k32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            k32.GlobalUnlock(handle)
    except Exception:
        return None
    finally:
        try:
            u32.CloseClipboard()
        except Exception:
            pass


def _clipboard_set_text(text: str, user32=None, kernel32=None, *, private: bool = True, backup=None) -> bool:
    """将 Unicode 文本写入 Windows 剪贴板（UTF-16LE 含代理对，默认附带隐私标记防进历史/云同步）。"""
    if not IS_WINDOWS and user32 is None:
        return False
    u32 = user32 if user32 is not None else _user32
    k32 = kernel32 if kernel32 is not None else _kernel32
    raw = str(text or "").encode("utf-16-le") + b"\x00\x00"
    if not _clipboard_open_retry(u32):
        return False
    try:
        if backup is not None:
            if backup["truncated"] or (backup["skippedFormats"] and not backup["formats"]):
                return False
            if backup["sequenceNumber"] != clipboard_sequence_number(u32):
                return False
        if not u32.EmptyClipboard():
            return False
        if not _clipboard_write_hglobal(u32, k32, CF_UNICODETEXT, raw):
            return False
        if private:
            _clipboard_write_privacy_markers(u32, k32)
        if backup is not None:
            backup["writtenSeq"] = clipboard_sequence_number(u32)
        return True
    except Exception:
        return False
    finally:
        try:
            u32.CloseClipboard()
        except Exception:
            pass


clipboard_get_text = _clipboard_get_text
clipboard_set_text = _clipboard_set_text


def _visible_same_pid_popups(hwnd: int) -> list[int]:
    """枚举与目标窗口同进程、当前可见且非主窗的弹出菜单/浮窗（按 Z 序从顶向下）。"""
    if not IS_WINDOWS or not hwnd:
        return []
    target_pid = wt.DWORD(0)
    try:
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
    except Exception:
        return []
    if not target_pid.value:
        return []
    main_rect = _window_rect(hwnd)
    main_area = max(1, int(main_rect[2]) * int(main_rect[3]))
    found: list[int] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(h, _lp):
        hi = int(h or 0)
        if not hi or hi == int(hwnd):
            return True
        try:
            if not _user32.IsWindowVisible(hi) or _user32.IsIconic(hi):
                return True
            pid = wt.DWORD(0)
            _user32.GetWindowThreadProcessId(hi, ctypes.byref(pid))
            if pid.value != target_pid.value:
                return True
            rc = _window_rect(hi)
            if rc[2] < 24 or rc[3] < 16:
                return True
            style = int(_user32.GetWindowLongW(hi, GWL_STYLE) or 0) & 0xFFFFFFFF
            owner = int(_user32.GetWindow(hi, GW_OWNER) or 0)
            if (style & WS_POPUP) or owner == int(hwnd) or (rc[2] * rc[3]) < main_area:
                found.append(hi)
        except Exception:
            pass
        return True

    try:
        _user32.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        pass
    return found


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


# ─────────────────────────── 紧凑观测行格式化与 OCR 去重（M2-3） ───────────────────────────

_PATTERN_ACTION_VERB_MAP = {
    "Invoke": "invoke",
    "SelectionItem": "select",
    "Value": "set_value",
    "Toggle": "toggle",
    "ExpandCollapse": "expand",
    "Scroll": "scroll",
    "CanvasCoordinates": "click",
}

_CLIPPED_LINE_PREFIX = "[贴边可能截断]"


def _compact_clean_inline(raw: str, limit: int = 120) -> str:
    s = re.sub(r"[\r\n\t]+", " ", str(raw or "")).strip()
    if len(s) > limit:
        s = s[: max(1, limit - 1)].rstrip() + "…"
    return s.replace('"', "'")


def format_control_compact_line(ctrl: dict, window_origin: tuple[int, int] | None = None) -> str:
    """将单个 UIA/DOM 控件字典格式化为紧凑单行：`[el_12] Button "发送" 820,640,64,28 invoke`。"""
    if not isinstance(ctrl, dict):
        return str(ctrl or "")
    eid = str(ctrl.get("elementId") or ctrl.get("id") or "").strip()
    role = str(ctrl.get("role") or ctrl.get("controlType") or "Control").strip() or "Control"
    name = _compact_clean_inline(ctrl.get("name") or "", limit=120)

    coords = ""
    rb = ctrl.get("relBounds")
    if isinstance(rb, (list, tuple)) and len(rb) == 4:
        coords = f"{int(rb[0])},{int(rb[1])},{int(rb[2])},{int(rb[3])}"
    else:
        b = ctrl.get("bounds") or ctrl.get("rect")
        if isinstance(b, (list, tuple)) and len(b) == 4:
            bx, by, bw, bh = int(b[0]), int(b[1]), int(b[2]), int(b[3])
            if window_origin is not None:
                bx -= int(window_origin[0])
                by -= int(window_origin[1])
            coords = f"{bx},{by},{bw},{bh}"
        elif isinstance(b, dict):
            bx = int(b.get("x") or 0)
            by = int(b.get("y") or 0)
            bw = int(b.get("w") or b.get("width") or 0)
            bh = int(b.get("h") or b.get("height") or 0)
            if window_origin is not None:
                bx -= int(window_origin[0])
                by -= int(window_origin[1])
            coords = f"{bx},{by},{bw},{bh}"

    verbs: list[str] = []
    for pat in ctrl.get("patterns") or []:
        verb = _PATTERN_ACTION_VERB_MAP.get(str(pat), str(pat).lower())
        if verb and verb not in verbs:
            verbs.append(verb)

    parts: list[str] = []
    if eid:
        parts.append(f"[{eid}]")
    parts.append(role)
    if name:
        parts.append(f'"{name}"')
    if coords:
        parts.append(coords)
    if verbs:
        parts.append(",".join(verbs))

    val = _compact_clean_inline(ctrl.get("value") or "", limit=80)
    if val:
        parts.append(f'val="{val}"')
    aid = _compact_clean_inline(ctrl.get("aid") or "", limit=36)
    if aid and aid != name:
        parts.append(f"#{aid}")
    if ctrl.get("enabled") is False:
        parts.append("disabled")
    if ctrl.get("offscreen") is True:
        parts.append("offscreen")
    if ctrl.get("toggleState") is not None:
        parts.append(f"toggle={ctrl['toggleState']}")
    if ctrl.get("expandCollapseState") is not None:
        parts.append(f"expand={ctrl['expandCollapseState']}")
    if ctrl.get("isSelected") is True:
        parts.append("selected")
    return " ".join(parts)


def format_controls_compact(controls: list[dict], window_origin: tuple[int, int] | None = None) -> list[str]:
    """将控件列表批量格式化为紧凑单行列表。"""
    return [format_control_compact_line(c, window_origin=window_origin) for c in (controls or []) if isinstance(c, dict)]


def format_ocr_line_compact(line: dict | str) -> str:
    """将单条 OCR 行格式化为紧凑行 `text @ x,y,w,h`（保留贴边截断提示，去除冗余 id/center 字典键）。"""
    if isinstance(line, str):
        return line.strip()
    if not isinstance(line, dict):
        return str(line or "").strip()
    text = re.sub(r"[\r\n]+", " ", str(line.get("text") or "")).strip()
    prefix = f"{_CLIPPED_LINE_PREFIX} " if line.get("clipped") else ""
    b = line.get("bounds")
    if isinstance(b, (list, tuple)) and len(b) == 4:
        coord = f"{int(b[0])},{int(b[1])},{int(b[2])},{int(b[3])}"
        return f"{prefix}{text} @ {coord}" if text else f"{prefix}@ {coord}"
    return f"{prefix}{text}".strip()


def _strip_ocr_line_decor(raw: str) -> str:
    s = str(raw or "").strip()
    if s.startswith(_CLIPPED_LINE_PREFIX):
        s = s[len(_CLIPPED_LINE_PREFIX):].strip()
    s = re.sub(r"\s+@\s*-?\d+,-?\d+,-?\d+,-?\d+\s*$", "", s)
    return s.strip()


def is_ocr_text_duplicate_of_lines(ocr_text: str, ocr_lines: list) -> bool:
    """判断 `ocrText` 是否与 `ocrLines` 完全重复（含截断前缀与贴边前缀），避免同一份 OCR 文本被双倍序列化。"""
    raw_text = str(ocr_text or "").strip()
    if not raw_text or not isinstance(ocr_lines, list) or not ocr_lines:
        return False
    line_texts: list[str] = []
    for entry in ocr_lines:
        if isinstance(entry, dict):
            t = _strip_ocr_line_decor(entry.get("text") or "")
        elif isinstance(entry, str):
            t = _strip_ocr_line_decor(entry)
        else:
            t = ""
        if t:
            line_texts.append(t)
    if not line_texts:
        return False

    line_set = set(line_texts)
    joined_plain = "\n".join(line_texts)
    text_lines = [_strip_ocr_line_decor(ln) for ln in raw_text.splitlines() if ln.strip()]
    if not text_lines:
        return True
    if all(ln in line_set for ln in text_lines):
        return True
    # 若 ocrText 因 max_text_chars 在最后一行被截断，除末行外其余行全部来自 ocrLines 且末行是某行前缀
    if len(text_lines) >= 1 and all(ln in line_set for ln in text_lines[:-1]):
        last = text_lines[-1]
        if any(lt.startswith(last) for lt in line_texts):
            return True
    joined_norm = "\n".join(text_lines)
    return joined_plain.startswith(joined_norm)


def _extract_window_origin(res: dict) -> tuple[int, int] | None:
    b = res.get("bounds") or res.get("windowBounds")
    if isinstance(b, dict) and ("x" in b or "y" in b):
        return (int(b.get("x") or 0), int(b.get("y") or 0))
    if isinstance(b, (list, tuple)) and len(b) >= 2:
        return (int(b[0] or 0), int(b[1] or 0))
    return None


def compact_observe_payload(
    res: dict,
    *,
    compact_controls: bool = True,
    compact_ocr: bool = True,
) -> dict:
    """将 `desktop_observe` / `observe_window` 的原始结果压缩为面向模型的低 Token 紧凑表示（不原地修改入参）。

    - 控件树：`controls` 字典数组 -> `controlsCompact` 紧凑单行文本，剔除重复/默认字段（如 enabled=true、offscreen=false、空 aid/value、双份 bounds）；
    - OCR 去重：当 `ocrText` 与 `ocrLines` 内容重复时移除 `ocrText`，并将 `ocrLines` 压缩为 `text @ x,y,w,h` 字符串列表；
    - 剥离固定长说明字段（如 `coordinateSystem`），保留 `targetId`/`snapshotVersion`/`controlCount`/`bounds`/`image`/`imageScale` 等全部语义与坐标字段。
    """
    if not isinstance(res, dict):
        return res
    out = dict(res)
    origin = _extract_window_origin(out)

    if compact_controls:
        raw_controls = out.get("controls")
        raw_elements = out.get("elements")
        src_list = raw_controls if isinstance(raw_controls, list) else (raw_elements if isinstance(raw_elements, list) else None)
        if src_list is not None:
            compact_lines = format_controls_compact(src_list, window_origin=origin)
            out["controlCount"] = int(out.get("controlCount") if out.get("controlCount") is not None else len(src_list))
            out["controlsCompact"] = "\n".join(compact_lines)
            out["compactFormat"] = '[id] Role "Name" x,y,w,h actions (window-relative)'
            out.pop("controls", None)
            out.pop("elements", None)
        # 剔除冗余固定说明与默认布尔字段，显著降低元数据开销
        out.pop("coordinateSystem", None)
        if out.get("canObserve") is True:
            out.pop("canObserve", None)
        if out.get("canUiaControl") is True:
            out.pop("canUiaControl", None)
        if out.get("selfElevated") is False:
            out.pop("selfElevated", None)
        if out.get("elevated") is False:
            out.pop("elevated", None)
        if out.get("isExternalBrowser") is False:
            out.pop("isExternalBrowser", None)
        if out.get("documentFound") is False:
            out.pop("documentFound", None)
        if out.get("webContentControlCount") == 0:
            out.pop("webContentControlCount", None)
        if out.get("inputIsolation") == "non_intrusive_uia":
            out.pop("inputIsolation", None)

    if compact_ocr:
        raw_ocr_lines = out.get("ocrLines")
        raw_ocr_text = out.get("ocrText")
        if isinstance(raw_ocr_lines, list) and raw_ocr_lines:
            if isinstance(raw_ocr_text, str) and raw_ocr_text.strip():
                if is_ocr_text_duplicate_of_lines(raw_ocr_text, raw_ocr_lines):
                    out.pop("ocrText", None)
            out["ocrLines"] = [format_ocr_line_compact(ln) for ln in raw_ocr_lines]
            out.setdefault("ocrLineCount", len(out["ocrLines"]))
            if out.get("ocrClippedCount") == 0:
                out.pop("ocrClippedCount", None)

    return out
