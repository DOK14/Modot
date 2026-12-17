#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot Computer Use 同步硬件系统指针（Windows 原生 SetSystemCursor + 三重保底瞬时还原）。

设计原则：
    1. 零延迟、永不被挡：直接替换当前会话内存中的 Windows 硬件系统指针（OCR_NORMAL / OCR_HAND /
       OCR_APPSTARTING / OCR_IBEAM），由显卡硬件光标层直接合成在所有窗口、任务栏与叠加层之上，
       且天然绝不进入 `PrintWindow` 单窗截图与本地 OCR。
    2. 与 Modot 状态实时同步：以 Modot 标志性的光学眼（MOSS/HAL 风格）与箭头组合，一眼区分：
       - `background`：深炭白边箭头 + 冷静天蓝光学眼（后台查看/滚轮，未占键鼠）
       - `notice`：深炭白边箭头 + 琥珀金光学眼与实时倒计时收缩扇环（即将借用键鼠，动鼠暂缓 / Esc 取消）
       - `borrowing`：炽橙高亮边框箭头 + 炽橙点亮态光学眼（Modot 正在使用键鼠，一动即还）
       - `yielding`：深炭白边箭头 + 翡翠绿暂停光学眼（已让给你，等你停手继续）
       - `released`：深炭白边箭头 + 翡翠绿归还对勾光学眼（已用完归还，2.6s 后自动还原原系统指针）
    3. 三重防残留保底：仅改内存指针、绝不写注册表；自带 TTL 自动还原看门狗 + `atexit` 退出还原 +
       宿主进程在子进程强杀/停止/关闭时兜底调用 `SystemParametersInfoW(SPI_SETCURSORS)` 秒级还原用户原指针。
"""
from __future__ import annotations

import atexit
import ctypes
from ctypes import wintypes as wt
import math
import os
import sys
import threading
import time

IS_WINDOWS = sys.platform == "win32"

OCR_NORMAL = 32512
OCR_IBEAM = 32513
OCR_HAND = 32649
OCR_APPSTARTING = 32650
SPI_SETCURSORS = 0x0057
BI_BITFIELDS = 3

_HIGH_PRIORITY_STAGES = frozenset({"notice", "borrowing", "yielding", "released"})
_DEFAULT_CURSOR_SIZE = 44
_SESSION_WATCHDOG_TTL_SEC = 45.0

if IS_WINDOWS:
    class _ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wt.BOOL),
            ("xHotspot", wt.DWORD),
            ("yHotspot", wt.DWORD),
            ("hbmMask", wt.HBITMAP),
            ("hbmColor", wt.HBITMAP),
        ]

    class _BITMAPV5HEADER(ctypes.Structure):
        _fields_ = [
            ("bV5Size", wt.DWORD),
            ("bV5Width", wt.LONG),
            ("bV5Height", wt.LONG),
            ("bV5Planes", wt.WORD),
            ("bV5BitCount", wt.WORD),
            ("bV5Compression", wt.DWORD),
            ("bV5SizeImage", wt.DWORD),
            ("bV5XPelsPerMeter", wt.LONG),
            ("bV5YPelsPerMeter", wt.LONG),
            ("bV5ClrUsed", wt.DWORD),
            ("bV5ClrImportant", wt.DWORD),
            ("bV5RedMask", wt.DWORD),
            ("bV5GreenMask", wt.DWORD),
            ("bV5BlueMask", wt.DWORD),
            ("bV5AlphaMask", wt.DWORD),
            ("bV5CSType", wt.DWORD),
            ("bV5Endpoints", ctypes.c_byte * 36),
            ("bV5GammaRed", wt.DWORD),
            ("bV5GammaGreen", wt.DWORD),
            ("bV5GammaBlue", wt.DWORD),
            ("bV5Intent", wt.DWORD),
            ("bV5ProfileData", wt.DWORD),
            ("bV5ProfileSize", wt.DWORD),
            ("bV5Reserved", wt.DWORD),
        ]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32

    _gdi32.CreateDIBSection.argtypes = [
        wt.HDC, ctypes.c_void_p, wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wt.HBITMAP
    _gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p]
    _gdi32.CreateBitmap.restype = wt.HBITMAP
    _gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
    _gdi32.DeleteObject.restype = wt.BOOL
    _user32.GetDC.argtypes = [wt.HWND]
    _user32.GetDC.restype = wt.HDC
    _user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.CreateIconIndirect.argtypes = [ctypes.POINTER(_ICONINFO)]
    _user32.CreateIconIndirect.restype = wt.HICON
    _user32.DestroyIcon.argtypes = [wt.HICON]
    _user32.DestroyIcon.restype = wt.BOOL
    _user32.SetSystemCursor.argtypes = [wt.HICON, wt.DWORD]
    _user32.SetSystemCursor.restype = wt.BOOL
    _user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
    _user32.SystemParametersInfoW.restype = wt.BOOL
    if hasattr(_user32, "GetDpiForSystem"):
        _user32.GetDpiForSystem.argtypes = []
        _user32.GetDpiForSystem.restype = wt.UINT


def preferred_cursor_size() -> int:
    """按系统 DPI 计算与原生 Windows 箭头等比例的精巧尺寸（100%=32px, 150%=44px, 200%=56px）。"""
    if not IS_WINDOWS:
        return _DEFAULT_CURSOR_SIZE
    try:
        if hasattr(_user32, "GetDpiForSystem"):
            dpi = int(_user32.GetDpiForSystem() or 0)
            if 72 <= dpi <= 480:
                return max(32, min(56, int(round(29.5 * (dpi / 96.0)))))
    except Exception:
        pass
    return _DEFAULT_CURSOR_SIZE


def is_cursor_sync_disabled() -> bool:
    return (
        (not IS_WINDOWS)
        or os.environ.get("HARNESS_START_HIDDEN") == "1"
        or os.environ.get("MODOT_DISABLE_DESKTOP_OVERLAY") == "1"
        or os.environ.get("MODOT_DISABLE_SYSTEM_CURSOR") == "1"
    )


def restore_system_cursors(*, force: bool = False) -> bool:
    """瞬间还原 Windows 当前会话的全部系统指针为用户原本的方案（不写注册表）。"""
    if not IS_WINDOWS:
        return False
    if (not force) and is_cursor_sync_disabled():
        return False
    try:
        return bool(_user32.SystemParametersInfoW(SPI_SETCURSORS, 0, None, 0))
    except Exception:
        return False


def _stage_palette(stage: str) -> dict:
    s = str(stage or "background").strip().lower()
    if s == "notice":
        return dict(
            stage="notice",
            arrow_fill=(22, 24, 28, 255),
            arrow_outline=(255, 255, 255, 255),
            ring=(255, 176, 32, 255),        # Amber #FFB020
            ring_dim=(92, 66, 22, 235),
            core=(255, 206, 96, 255),
            glow=(255, 176, 32, 90),
        )
    if s == "borrowing":
        return dict(
            stage="borrowing",
            arrow_fill=(20, 21, 25, 255),
            arrow_outline=(255, 122, 26, 255),  # Vivid Modot Orange #FF7A1A
            ring=(255, 122, 26, 255),
            ring_dim=(110, 48, 12, 240),
            core=(255, 188, 118, 255),
            glow=(255, 122, 26, 135),
        )
    if s in {"yielding", "released"}:
        return dict(
            stage=s,
            arrow_fill=(22, 24, 28, 255),
            arrow_outline=(255, 255, 255, 255),
            ring=(24, 194, 147, 255),        # Crisp Emerald #18C293
            ring_dim=(16, 76, 58, 235),
            core=(238, 255, 249, 255),
            glow=(24, 194, 147, 100),
        )
    return dict(
        stage="background",
        arrow_fill=(22, 24, 28, 255),
        arrow_outline=(255, 255, 255, 255),
        ring=(91, 157, 255, 255),            # Calm Sky-Blue #5B9DFF
        ring_dim=(32, 56, 98, 235),
        core=(170, 208, 255, 255),
        glow=(91, 157, 255, 95),
    )


def _render_cursor_rgba_pillow(
    stage: str,
    *,
    kind: str = "arrow",
    progress: float | None = None,
    size: int = _DEFAULT_CURSOR_SIZE,
) -> tuple[bytes, int, int]:
    """4x 超采样绘制精巧比例的 Modot 同步光学眼指针，返回 (bgra_bytes, hotspot_x, hotspot_y)。"""
    from PIL import Image, ImageDraw

    pal = _stage_palette(stage)
    # 以 64 为基准坐标系，再平滑缩放到目标精巧尺寸（例如 150% DPI 下 44x44，与原生箭头等大不显臃肿）
    base = 64
    s = 4
    W = base * s
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    scale_to_out = float(size) / float(base)

    if kind == "ibeam":
        # 经典高对比度文本光标（热区在竖线正中）
        hx_b, hy_b = 14, 21
        cx = hx_b * s
        top_y = 6 * s
        bot_y = 36 * s
        cap = 5 * s
        out_c = pal["arrow_outline"]
        in_c = pal["arrow_fill"]
        draw.line([(cx, top_y), (cx, bot_y)], fill=out_c, width=5 * s)
        draw.line([(cx - cap, top_y), (cx + cap, top_y)], fill=out_c, width=5 * s)
        draw.line([(cx - cap, bot_y), (cx + cap, bot_y)], fill=out_c, width=5 * s)
        draw.line([(cx, top_y + s), (cx, bot_y - s)], fill=in_c, width=2 * s)
        draw.line([(cx - cap + s, top_y), (cx + cap - s, top_y)], fill=in_c, width=2 * s)
        draw.line([(cx - cap + s, bot_y), (cx + cap - s, bot_y)], fill=in_c, width=2 * s)
    else:
        # 经典锐利箭头（热区就在尖端，点击 0 偏移）
        hx_b, hy_b = 3, 2
        pts = [
            (3 * s, 2 * s),
            (3 * s, 35 * s),
            (11 * s, 27 * s),
            (17 * s, 39 * s),
            (22 * s, 36 * s),
            (16 * s, 24 * s),
            (27 * s, 24 * s),
        ]
        shadow_pts = [(x + 1 * s, y + 1.5 * s) for x, y in pts]
        draw.polygon(shadow_pts, fill=(0, 0, 0, 72))
        outline_w = int((3.5 if pal["stage"] == "borrowing" else 2.8) * s)
        draw.polygon(pts, fill=pal["arrow_fill"])
        draw.line(pts + [pts[0]], fill=pal["arrow_outline"], width=outline_w, joint="curve")
        if pal["stage"] == "borrowing":
            inner_pts = [
                (5.2 * s, 5.8 * s),
                (5.2 * s, 30.8 * s),
                (11.3 * s, 24.8 * s),
                (17.5 * s, 36.2 * s),
                (19.6 * s, 35.0 * s),
                (13.6 * s, 22.2 * s),
                (23.5 * s, 22.2 * s),
            ]
            draw.polygon(inner_pts, fill=(24, 25, 29, 255))

    # 右下角 Modot 光学眼徽章（精巧紧凑，不抢主箭头比例）
    ox, oy = 44 * s, 44 * s
    outer_r = 15.5 * s
    ring_w = 3.3 * s

    halo_r = outer_r + 2.2 * s
    draw.ellipse([ox - halo_r, oy - halo_r, ox + halo_r, oy + halo_r], fill=pal["glow"])
    draw.ellipse([ox - outer_r, oy - outer_r, ox + outer_r, oy + outer_r], fill=(13, 15, 19, 248))

    ring_box = [ox - outer_r, oy - outer_r, ox + outer_r, oy + outer_r]
    st = pal["stage"]
    if st == "notice":
        draw.ellipse(ring_box, outline=pal["ring_dim"], width=int(ring_w))
        ratio = 1.0 if progress is None else max(0.06, min(1.0, float(progress)))
        sweep = 360.0 * ratio
        draw.arc(ring_box, start=-90.0, end=-90.0 + sweep, fill=pal["ring"], width=int(ring_w + 0.6 * s))
    else:
        draw.ellipse(ring_box, outline=pal["ring"], width=int(ring_w))

    inner_r = 10.2 * s
    draw.ellipse([ox - inner_r, oy - inner_r, ox + inner_r, oy + inner_r], fill=(10, 12, 16, 255), outline=(42, 48, 58, 220), width=max(1, int(1.0 * s)))

    if st == "released":
        ck = [
            (ox - 5.6 * s, oy + 0.5 * s),
            (ox - 1.4 * s, oy + 4.8 * s),
            (ox + 6.4 * s, oy - 4.4 * s),
        ]
        draw.line(ck, fill=pal["core"], width=int(2.9 * s), joint="curve")
    elif st == "yielding":
        bar_w = int(2.6 * s)
        draw.rounded_rectangle([ox - 5.0 * s, oy - 5.0 * s, ox - 5.0 * s + bar_w, oy + 5.0 * s], radius=int(1.2 * s), fill=pal["core"])
        draw.rounded_rectangle([ox + 2.4 * s, oy - 5.0 * s, ox + 2.4 * s + bar_w, oy + 5.0 * s], radius=int(1.2 * s), fill=pal["core"])
    elif st == "borrowing":
        mid_r = 7.0 * s
        core_r = 4.0 * s
        draw.ellipse([ox - mid_r, oy - mid_r, ox + mid_r, oy + mid_r], fill=(255, 122, 26, 220))
        draw.ellipse([ox - core_r, oy - core_r, ox + core_r, oy + core_r], fill=(255, 240, 222, 255))
    else:
        pupil_r = 5.2 * s
        core_r = 2.5 * s
        draw.ellipse([ox - pupil_r, oy - pupil_r, ox + pupil_r, oy + pupil_r], fill=pal["ring"])
        draw.ellipse([ox - core_r, oy - core_r, ox + core_r, oy + core_r], fill=pal["core"])

    glass_box = [ox - 10.8 * s, oy - 10.8 * s, ox + 10.8 * s, oy + 10.8 * s]
    draw.arc(glass_box, start=205, end=258, fill=(255, 255, 255, 105), width=max(1, int(1.3 * s)))

    resized = img.resize((size, size), Image.Resampling.LANCZOS)
    rgba = resized.tobytes()
    bgra = bytearray(len(rgba))
    bgra[0::4] = rgba[2::4]
    bgra[1::4] = rgba[1::4]
    bgra[2::4] = rgba[0::4]
    bgra[3::4] = rgba[3::4]
    hx = max(0, min(size - 1, int(round(hx_b * scale_to_out))))
    hy = max(0, min(size - 1, int(round(hy_b * scale_to_out))))
    return bytes(bgra), hx, hy


def _render_cursor_bgra_fallback(stage: str, *, kind: str = "arrow", size: int = _DEFAULT_CURSOR_SIZE) -> tuple[bytes, int, int]:
    """无 Pillow 时的纯标准库极简兜底渲染（保证永远不会因缺少可选库而崩溃）。"""
    pal = _stage_palette(stage)
    buf = bytearray(size * size * 4)
    r, g, b, _ = pal["ring"]
    k = float(size) / 64.0
    cx, cy = 44.0 * k, 44.0 * k
    r_out, r_in, r_core = 15.5 * k, 12.0 * k, 5.0 * k
    for y in range(size):
        for x in range(size):
            off = (y * size + x) * 4
            ax, ay = x / k, y / k
            in_arrow = (3 <= ax <= 24 and 2 <= ay <= 32 and (ax - 3) <= (ay - 2) and (ay - 2) <= 28)
            dist = math.hypot(x - cx, y - cy)
            if dist <= r_out:
                if dist >= r_in or dist <= r_core:
                    buf[off:off + 4] = bytes((b, g, r, 255))
                else:
                    buf[off:off + 4] = b"\x13\x0f\x0d\xf0"
            elif in_arrow:
                buf[off:off + 4] = b"\xff\xff\xff\xff" if (ax < 4.2 or abs((ax - 3) - (ay - 2)) < 1.3) else b"\x1c\x18\x16\xff"
    return bytes(buf), max(0, int(round(3 * k))), max(0, int(round(2 * k)))


def render_cursor_bgra(
    stage: str,
    *,
    kind: str = "arrow",
    progress: float | None = None,
    size: int | None = None,
) -> tuple[bytes, int, int]:
    eff_size = int(size) if size else preferred_cursor_size()
    try:
        return _render_cursor_rgba_pillow(stage, kind=kind, progress=progress, size=eff_size)
    except Exception:
        return _render_cursor_bgra_fallback(stage, kind=kind, size=eff_size)


def _create_hcursor_from_bgra(bgra: bytes, size: int, hx: int, hy: int) -> int:
    if not IS_WINDOWS or len(bgra) != size * size * 4:
        return 0
    bi = _BITMAPV5HEADER()
    bi.bV5Size = ctypes.sizeof(_BITMAPV5HEADER)
    bi.bV5Width = size
    bi.bV5Height = -size  # top-down 32-bit DIB
    bi.bV5Planes = 1
    bi.bV5BitCount = 32
    bi.bV5Compression = BI_BITFIELDS
    bi.bV5RedMask = 0x00FF0000
    bi.bV5GreenMask = 0x0000FF00
    bi.bV5BlueMask = 0x000000FF
    bi.bV5AlphaMask = 0xFF000000

    bits = ctypes.c_void_p()
    hdc = _user32.GetDC(0)
    if not hdc:
        return 0
    hbm_color = _gdi32.CreateDIBSection(hdc, ctypes.byref(bi), 0, ctypes.byref(bits), None, 0)
    _user32.ReleaseDC(0, hdc)
    if not hbm_color or not bits.value:
        if hbm_color:
            _gdi32.DeleteObject(hbm_color)
        return 0
    ctypes.memmove(bits.value, bgra, len(bgra))
    hbm_mask = _gdi32.CreateBitmap(size, size, 1, 1, None)
    if not hbm_mask:
        _gdi32.DeleteObject(hbm_color)
        return 0
    try:
        ii = _ICONINFO(False, int(hx), int(hy), hbm_mask, hbm_color)
        hcur = int(_user32.CreateIconIndirect(ctypes.byref(ii)) or 0)
        return hcur
    finally:
        _gdi32.DeleteObject(hbm_color)
        _gdi32.DeleteObject(hbm_mask)


class ModotSystemCursor:
    """跟随 Modot Computer Use 状态实时切换的系统硬件指针控制器（自带 TTL 自动还原与防泄漏守卫）。"""

    _SLOTS = (
        (OCR_NORMAL, "arrow"),
        (OCR_HAND, "arrow"),
        (OCR_APPSTARTING, "arrow"),
        (OCR_IBEAM, "ibeam"),
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = False
        self._session_active = False
        self._stage = ""
        self._expires_at = 0.0
        self._last_sig = ""
        self._size: int | None = None
        self._cache: dict[tuple[str, str, int, int], tuple[bytes, int, int]] = {}
        self._stop = threading.Event()
        self._watchdog: threading.Thread | None = None

    @staticmethod
    def _disabled() -> bool:
        return is_cursor_sync_disabled()

    def _ensure_watchdog_locked(self) -> None:
        if self._watchdog is not None and self._watchdog.is_alive():
            return
        self._stop.clear()
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="modot-cursor-watchdog", daemon=True)
        self._watchdog.start()

    def _watchdog_loop(self) -> None:
        while not self._stop.wait(0.15):
            action = ""
            with self._lock:
                if self._active and self._expires_at > 0.0 and time.monotonic() > self._expires_at:
                    if self._session_active and self._stage != "background":
                        # 本轮 Computer Use 仍在后台进行：归还对勾到期后平滑切回常驻蓝色「后台运行」指针，直到整轮结束
                        action = "fallback_bg"
                    else:
                        self._active = False
                        self._session_active = False
                        self._stage = ""
                        self._last_sig = ""
                        self._expires_at = 0.0
                        action = "restore"
            if action == "fallback_bg":
                self._apply_stage("background", progress=None, ttl_sec=_SESSION_WATCHDOG_TTL_SEC, background_only=False)
            elif action == "restore":
                restore_system_cursors()

    def _get_bitmap(self, stage: str, kind: str, bucket: int) -> tuple[bytes, int, int, int]:
        if self._size is None:
            self._size = preferred_cursor_size()
        sz = self._size
        key = (stage, kind, bucket, sz)
        cached = self._cache.get(key)
        if cached is not None:
            return cached[0], cached[1], cached[2], sz
        prog = (bucket / 8.0) if (stage == "notice" and bucket >= 0) else None
        rendered = render_cursor_bgra(stage, kind=kind, progress=prog, size=sz)
        self._cache[key] = rendered
        return rendered[0], rendered[1], rendered[2], sz

    def _apply_stage(self, stage: str, *, progress: float | None = None, ttl_sec: float = 14.0, background_only: bool = False) -> bool:
        if self._disabled():
            return False
        st = str(stage or "background").strip().lower()
        bucket = -1
        if st == "notice" and isinstance(progress, (int, float)):
            bucket = max(1, min(8, int(math.ceil(max(0.0, min(1.0, float(progress))) * 8.0))))
        sig = f"{st}:{bucket}"
        now_m = time.monotonic()
        with self._lock:
            self._session_active = True
            if background_only and self._active and now_m < self._expires_at and self._stage in _HIGH_PRIORITY_STAGES:
                return False
            self._stage = st
            self._expires_at = now_m + max(0.4, min(float(ttl_sec), 60.0))
            if self._active and sig == self._last_sig:
                return True
            self._last_sig = sig
            self._active = True
            self._ensure_watchdog_locked()

        applied_any = False
        for slot_id, kind in self._SLOTS:
            bgra, hx, hy, sz = self._get_bitmap(st, kind, bucket)
            hcur = _create_hcursor_from_bgra(bgra, sz, hx, hy)
            if not hcur:
                continue
            # SetSystemCursor 成功时接管并销毁 hcur；失败时必须主动 DestroyIcon 防句柄泄漏
            if _user32.SetSystemCursor(hcur, slot_id):
                applied_any = True
            else:
                _user32.DestroyIcon(hcur)
        if applied_any:
            mark_cursor_session_active()
        return applied_any

    def set_stage(self, stage: str, *, progress: float | None = None, ttl_sec: float = 14.0) -> bool:
        return self._apply_stage(stage, progress=progress, ttl_sec=ttl_sec, background_only=False)

    def set_background(self, *, ttl_sec: float = _SESSION_WATCHDOG_TTL_SEC) -> bool:
        return self._apply_stage("background", progress=None, ttl_sec=ttl_sec, background_only=True)

    def end_session(self) -> None:
        """整轮 Computer Use 结束（clear_focus）时调用：后台态立即还原原指针；若刚弹出归还对勾则让它短留后自动还原。"""
        should_restore = False
        now_m = time.monotonic()
        with self._lock:
            self._session_active = False
            if self._active:
                if self._stage == "released" and now_m < self._expires_at:
                    self._expires_at = min(self._expires_at, now_m + 3.2)
                else:
                    self._active = False
                    self._stage = ""
                    self._last_sig = ""
                    self._expires_at = 0.0
                    should_restore = True
        if should_restore:
            restore_system_cursors()

    def clear_background(self) -> None:
        """兼容入口：等价于结束本轮常驻后台态。"""
        self.end_session()

    def restore(self) -> None:
        should_restore = False
        with self._lock:
            self._session_active = False
            if self._active:
                self._active = False
                self._stage = ""
                self._last_sig = ""
                self._expires_at = 0.0
                should_restore = True
        if should_restore:
            restore_system_cursors()

    def close(self) -> None:
        self._stop.set()
        self.restore()


_GLOBAL_ACTIVE_FLAG = False


def mark_cursor_session_active() -> None:
    global _GLOBAL_ACTIVE_FLAG
    _GLOBAL_ACTIVE_FLAG = True


def _atexit_restore() -> None:
    if _GLOBAL_ACTIVE_FLAG:
        restore_system_cursors()


atexit.register(_atexit_restore)
