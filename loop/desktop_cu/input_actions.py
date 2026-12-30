#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿主机键鼠输入、人机协作闪借、后台滚轮校验、剪贴板中文防吃字粘贴与断言熔断 Mixin。"""
from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import os
import sys
import time

from .overlays import _Win32CoopHud, _Win32FocusOverlay
from .win32_core import *
from .win32_core import (
    _COOP, _CURSOR, _OCR, _RICH_EDIT_CLASSES, _VISUAL_ONLY_NOTICE, _bstr_to_str,
    _choose_ocr_scale, _clipboard_get_text, _clipboard_set_text, _com_release,
    _find_chromium_render_hwnd, _focused_child_hwnd, _is_chromium_window, _kernel32,
    _point_belongs_to_hwnd, _read_back_value, _should_use_paste,
    _utf16_code_units, _vtbl_call, _window_class, _window_class_u32, _window_state,
)

# ─────────────────────────── M2-5: Win32 IME 感知与临时切英文 ───────────────────────────

WM_IME_CONTROL = 0x0283
IMC_GETCONVERSIONMODE = 0x0001
IMC_SETCONVERSIONMODE = 0x0002
IMC_GETOPENSTATUS = 0x0005
IMC_SETOPENSTATUS = 0x0006

IME_CMODE_ALPHANUMERIC = 0x0000
IME_CMODE_NATIVE = 0x0001
IME_CMODE_KATAKANA = 0x0002
IME_CMODE_FULLSHAPE = 0x0008
_IME_CMODE_CJK_MASK = IME_CMODE_NATIVE | IME_CMODE_KATAKANA | IME_CMODE_FULLSHAPE
IME_CONTROL_TIMEOUT_MS = 120

# 常见 CJK 键盘布局语言 ID（简中/繁中/港/新/澳、日文、韩文）及主语言 ID（LANG_CHINESE=0x04 / LANG_JAPANESE=0x11 / LANG_KOREAN=0x12）
CJK_KEYBOARD_LANG_IDS = frozenset({0x0804, 0x0404, 0x0C04, 0x1004, 0x1404, 0x0411, 0x0412})
_CJK_PRIMARY_LANG_IDS = frozenset({0x04, 0x11, 0x12})
_MODIFIER_VKS = frozenset({0x10, 0x11, 0x12, 0x5B, 0x5C})

_imm32 = None
if IS_WINDOWS:
    try:
        _imm32 = ctypes.windll.imm32
        _imm32.ImmGetDefaultIMEWnd.argtypes = [wt.HWND]
        _imm32.ImmGetDefaultIMEWnd.restype = wt.HWND
    except Exception:
        _imm32 = None
    try:
        _u32_ime = ctypes.windll.user32
        _u32_ime.GetKeyboardLayout.argtypes = [wt.DWORD]
        _u32_ime.GetKeyboardLayout.restype = getattr(wt, "HKL", wt.HANDLE)
    except Exception:
        pass


def _is_cjk_keyboard_layout(hkl: int) -> bool:
    lang_id = int(hkl) & 0xFFFF
    if lang_id == 0:
        return False
    return (lang_id in CJK_KEYBOARD_LANG_IDS) or ((lang_id & 0x03FF) in _CJK_PRIMARY_LANG_IDS)


def _should_temporarily_switch_ime(vks: list[int]) -> bool:
    """快捷键组合（含修饰键）或单字母/数字 keypress 需临时切英文；纯功能方向键（Enter/Esc/Arrow）跳过。"""
    if not vks:
        return False
    if len(vks) >= 2 and any(int(vk) in _MODIFIER_VKS for vk in vks):
        return True
    return any((0x41 <= int(vk) <= 0x5A) or (0x30 <= int(vk) <= 0x39) for vk in vks)


def _ime_send_control(
    u32,
    ime_hwnd: int,
    cmd: int,
    value: int = 0,
    *,
    timeout_ms: int = IME_CONTROL_TIMEOUT_MS,
) -> tuple[bool, int]:
    """跨进程有界发送 WM_IME_CONTROL（SMTO_ABORTIFHUNG + 超时保护，绝不被假死窗口阻塞）。"""
    res = ctypes.c_size_t(0)
    try:
        ok = u32.SendMessageTimeoutW(
            int(ime_hwnd),
            WM_IME_CONTROL,
            int(cmd),
            int(value),
            SMTO_ABORTIFHUNG,
            max(20, int(timeout_ms)),
            ctypes.byref(res),
        )
    except Exception:
        return False, 0
    if not isinstance(ok, int) or isinstance(ok, bool) or not ok:
        return False, 0
    return True, int(res.value)


def _resolve_ime_hwnd(eff_hwnd: int, *, u32, imm32) -> int:
    candidates: list[int] = [int(eff_hwnd)]
    try:
        focus_h = _focused_child_hwnd(eff_hwnd, user32=u32)
        if focus_h and int(focus_h) not in candidates:
            candidates.append(int(focus_h))
    except Exception:
        pass
    for cand in candidates:
        try:
            ih = imm32.ImmGetDefaultIMEWnd(int(cand))
            if isinstance(ih, int) and not isinstance(ih, bool) and ih > 0:
                return int(ih)
        except Exception:
            continue
    return 0


def _query_ime_state(
    hwnd: int | None,
    *,
    user32=None,
    imm32=None,
    timeout_ms: int = IME_CONTROL_TIMEOUT_MS,
) -> dict:
    """跨进程检测目标窗口当前键盘布局与 IME 开关/转换模式（只读，不修改任何状态）。"""
    state: dict = {
        "supported": False,
        "hwnd": 0,
        "imeHwnd": 0,
        "hkl": 0,
        "cjkLayout": None,
        "openStatus": None,
        "conversionMode": None,
        "active": False,
    }
    if not IS_WINDOWS:
        return state
    u32 = user32 if user32 is not None else _dh()._user32
    imm = imm32 if imm32 is not None else getattr(_dh(), "_imm32", _imm32)
    if u32 is None or imm is None:
        return state
    eff_hwnd = int(hwnd or 0)
    if not eff_hwnd:
        try:
            fg = u32.GetForegroundWindow()
            if isinstance(fg, int) and not isinstance(fg, bool) and fg > 0:
                eff_hwnd = int(fg)
        except Exception:
            eff_hwnd = 0
    if not eff_hwnd:
        return state
    state["supported"] = True
    state["hwnd"] = eff_hwnd

    # 1. 检测目标窗口线程的键盘布局 HKL（非 CJK 布局如 en-US 0x0409 直接免查 IME）
    try:
        pid = wt.DWORD(0)
        tid = u32.GetWindowThreadProcessId(eff_hwnd, ctypes.byref(pid))
        if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
            get_kl = getattr(u32, "GetKeyboardLayout", None)
            if get_kl is not None:
                hkl = get_kl(tid)
                if isinstance(hkl, int) and not isinstance(hkl, bool) and hkl > 0:
                    state["hkl"] = int(hkl)
                    is_cjk = _is_cjk_keyboard_layout(hkl)
                    state["cjkLayout"] = is_cjk
                    if not is_cjk:
                        return state
    except Exception:
        pass

    # 2. 通过 ImmGetDefaultIMEWnd + SendMessageTimeoutW(WM_IME_CONTROL) 跨进程读 IME 状态
    ime_hwnd = _resolve_ime_hwnd(eff_hwnd, u32=u32, imm32=imm)
    if not ime_hwnd:
        return state
    state["imeHwnd"] = ime_hwnd

    ok_open, open_val = _ime_send_control(u32, ime_hwnd, IMC_GETOPENSTATUS, 0, timeout_ms=timeout_ms)
    ok_conv, conv_val = _ime_send_control(u32, ime_hwnd, IMC_GETCONVERSIONMODE, 0, timeout_ms=timeout_ms)
    orig_open = int(open_val) if ok_open else None
    orig_conv = int(conv_val) if ok_conv else None
    state["openStatus"] = orig_open
    state["conversionMode"] = orig_conv

    conv_native = (orig_conv is not None) and bool(orig_conv & _IME_CMODE_CJK_MASK)
    if orig_open == 0:
        # IME 已处于关闭/英文状态，即使休眠的 conversionMode 保留旧位也无需切
        active = False
    elif orig_open is not None and orig_open != 0:
        active = True if orig_conv is None else conv_native
    else:
        active = conv_native
    state["active"] = active
    return state


@contextlib.contextmanager
def _temporary_english_ime(
    hwnd: int | None,
    *,
    user32=None,
    imm32=None,
    timeout_ms: int = IME_CONTROL_TIMEOUT_MS,
):
    """在发送快捷键或单字母按键前临时将 CJK IME 切为英文态，退出时无条件恢复原状态。"""
    result = {
        "supported": False,
        "cjkLayout": None,
        "wasActive": False,
        "switched": False,
        "restored": False,
    }
    if not IS_WINDOWS:
        yield result
        return
    u32 = user32 if user32 is not None else _dh()._user32
    imm = imm32 if imm32 is not None else getattr(_dh(), "_imm32", _imm32)
    if u32 is None or imm is None:
        yield result
        return

    st = _query_ime_state(hwnd, user32=u32, imm32=imm, timeout_ms=timeout_ms)
    result["supported"] = bool(st["supported"])
    result["cjkLayout"] = st["cjkLayout"]
    if not st["active"] or not st["imeHwnd"]:
        # 已是英文/关闭态，0 次 IMC_SET* 写调用
        yield result
        return

    ime_hwnd = int(st["imeHwnd"])
    orig_open = st["openStatus"]
    orig_conv = st["conversionMode"]
    result["wasActive"] = True

    changed_conv = False
    changed_open = False
    try:
        if orig_conv is not None and (orig_conv & _IME_CMODE_CJK_MASK):
            english_conv = orig_conv & ~_IME_CMODE_CJK_MASK
            ok_sc, _ = _ime_send_control(u32, ime_hwnd, IMC_SETCONVERSIONMODE, english_conv, timeout_ms=timeout_ms)
            if ok_sc:
                changed_conv = True
        if orig_open is not None and orig_open != 0:
            ok_so, _ = _ime_send_control(u32, ime_hwnd, IMC_SETOPENSTATUS, 0, timeout_ms=timeout_ms)
            if ok_so:
                changed_open = True
        result["switched"] = bool(changed_open or changed_conv)
        yield result
    finally:
        restored_open = True
        restored_conv = True
        # 先恢复 openStatus，再恢复精确 conversionMode（防止部分输入法重开时重置转换位）
        if changed_open:
            try:
                ok_ro, _ = _ime_send_control(u32, ime_hwnd, IMC_SETOPENSTATUS, int(orig_open), timeout_ms=timeout_ms)
                restored_open = ok_ro
            except Exception:
                restored_open = False
        if changed_conv:
            try:
                ok_rc, _ = _ime_send_control(u32, ime_hwnd, IMC_SETCONVERSIONMODE, int(orig_conv), timeout_ms=timeout_ms)
                restored_conv = ok_rc
            except Exception:
                restored_conv = False
        if changed_open or changed_conv:
            result["restored"] = bool(restored_open and restored_conv)

def _dh():
    mod = sys.modules.get("loop.desktop_helper")
    if mod is not None:
        return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and hasattr(main_mod, "DesktopHelperEngine"):
        return main_mod
    from . import win32_core
    return win32_core


class InputActionsMixin:
    def _get_coop(self) -> _COOP.CooperativeInputController:
        coop = getattr(self, "_coop", None)
        if coop is None:
            coop = _COOP.CooperativeInputController()
            self._coop = coop
        return coop

    def _resolve_target_hwnd(self, hwnd: int | None) -> int:
        if hwnd:
            return int(hwnd)
        try:
            fg = _dh()._user32.GetForegroundWindow()
            if isinstance(fg, int) and not isinstance(fg, bool) and fg > 0:
                return int(fg)
        except Exception:
            pass
        return 0

    def _temporary_english_ime(self, hwnd: int | None):
        eff_hwnd = self._resolve_target_hwnd(hwnd)
        dh = _dh()
        return _temporary_english_ime(
            eff_hwnd,
            user32=dh._user32,
            imm32=getattr(dh, "_imm32", _imm32),
        )

    def _class_getter_override(self):
        dh_cls = getattr(_dh(), "_window_class", _window_class)
        return dh_cls if dh_cls is not _window_class else None

    def _is_terminal_target(self, hwnd: int | None) -> tuple[bool, str]:
        eff_hwnd = self._resolve_target_hwnd(hwnd)
        if not eff_hwnd:
            return False, ""
        return is_terminal_window(
            eff_hwnd,
            user32=_dh()._user32,
            class_getter=self._class_getter_override(),
        )

    def _uia_element_belongs_to_hwnd(self, el_ptr: int, hwnd: int) -> bool:
        """核验 UIA 焦点元素确实归属于目标窗口，防止误读其他窗口或测试环境下读到宿主真实焦点。"""
        if not el_ptr or not hwnd:
            return False
        dh = _dh()
        u32 = dh._user32
        vcall = dh._vtbl_call
        try:
            target_pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(target_pid))
            if int(target_pid.value or 0) <= 0:
                return False
            el_pid = ctypes.c_int(0)
            hr_pid = vcall(el_ptr, 20, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(el_pid))
            if hr_pid != 0 or int(el_pid.value or 0) != int(target_pid.value):
                return False
            el_hwnd = wt.HWND()
            hr_h = vcall(el_ptr, 36, ctypes.c_long, [ctypes.POINTER(wt.HWND)], ctypes.byref(el_hwnd))
            if hr_h == 0 and el_hwnd.value:
                eh = int(el_hwnd.value)
                if eh == int(hwnd):
                    return True
                is_c = u32.IsChild(hwnd, eh)
                if isinstance(is_c, int) and not isinstance(is_c, bool) and is_c:
                    return True
                root_h = u32.GetAncestor(eh, GA_ROOT)
                if isinstance(root_h, int) and not isinstance(root_h, bool) and int(root_h) == int(hwnd):
                    return True
                return False
            return True
        except Exception:
            return False

    def _strip_richedit_cr(self, hwnd: int | None, el_ptr: int, actual: str) -> str:
        if not hwnd or not el_ptr or not actual.endswith("\r"):
            return actual
        dh = _dh()
        u32 = dh._user32
        try:
            el_hwnd = wt.HWND()
            hr = dh._vtbl_call(el_ptr, 36, ctypes.c_long, [ctypes.POINTER(wt.HWND)], ctypes.byref(el_hwnd))
            if hr != 0 or not el_hwnd.value:
                return actual
            eh = int(el_hwnd.value)
            cls_getter = self._class_getter_override()
            if cls_getter is not None:
                cls_l = str(cls_getter(eh) or "").strip().casefold()
            else:
                buf = ctypes.create_unicode_buffer(128)
                u32.GetClassNameW(eh, buf, len(buf))
                cls_l = buf.value.strip().casefold()
            if cls_l in _RICH_EDIT_CLASSES:
                mode_res = ctypes.c_size_t(0)
                ok_mode = u32.SendMessageTimeoutW(
                    eh, EM_GETTEXTMODE, 0, 0, SMTO_ABORTIFHUNG, 150, ctypes.byref(mode_res),
                )
                if isinstance(ok_mode, int) and not isinstance(ok_mode, bool) and ok_mode and (int(mode_res.value) & TM_RICHTEXT):
                    return actual.removesuffix("\r")
        except Exception:
            pass
        return actual

    def _read_uia_element_text(
        self,
        el_ptr: int,
        expected: str,
        *,
        hwnd: int | None,
        is_chromium: bool,
    ) -> tuple[str | None, str]:
        """优先尝试 UIA ValuePattern，再尝试 UIA TextPattern 读回控件文本。"""
        if not el_ptr or not IS_WINDOWS:
            return None, ""
        dh = _dh()
        vcall = dh._vtbl_call
        b2s = getattr(dh, "_bstr_to_str", _bstr_to_str)
        rel = dh._com_release

        # 1. ValuePattern
        try:
            pat_ptr = ctypes.c_void_p()
            hr_v = vcall(
                el_ptr,
                14,
                ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                UIA_VALUE_PATTERN_ID,
                ctypes.byref(IID_VALUE),
                ctypes.byref(pat_ptr),
            )
            if hr_v == 0 and pat_ptr.value:
                try:
                    val = _read_back_value(
                        pat_ptr.value,
                        expected,
                        chromium=is_chromium,
                        vtbl_call=vcall,
                        bstr_to_str=b2s,
                    )
                finally:
                    rel(pat_ptr)
                if val is not None:
                    return self._strip_richedit_cr(hwnd, el_ptr, val), "uia_value"
        except Exception:
            pass

        # 2. TextPattern (DocumentRange.GetText)
        try:
            tpat_ptr = ctypes.c_void_p()
            hr_t = vcall(
                el_ptr,
                14,
                ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                UIA_TEXT_PATTERN_ID,
                ctypes.byref(IID_TEXT),
                ctypes.byref(tpat_ptr),
            )
            if hr_t == 0 and tpat_ptr.value:
                try:
                    max_chars = min(262144, max(65536, len(expected) * 2 + 4096))
                    txt_val = read_back_text_pattern(
                        tpat_ptr.value,
                        expected,
                        chromium=is_chromium,
                        max_chars=max_chars,
                        vtbl_call=vcall,
                        bstr_to_str=b2s,
                        com_release=rel,
                    )
                finally:
                    rel(tpat_ptr)
                if txt_val is not None:
                    return self._strip_richedit_cr(hwnd, el_ptr, txt_val), "uia_text"
        except Exception:
            pass

        return None, ""

    def _read_input_text_non_destructive(
        self,
        hwnd: int | None,
        expected: str,
        *,
        element_id: str = "",
        snapshot_version: str = "",
    ) -> tuple[str | None, str]:
        """非破坏性输入读回：依次尝试 UIA ValuePattern -> UIA TextPattern -> Win32 WM_GETTEXT，绝不碰剪贴板与快捷键。"""
        if not IS_WINDOWS:
            return None, ""
        dh = _dh()
        eff_hwnd = self._resolve_target_hwnd(hwnd)
        cls_getter = self._class_getter_override()
        win_cls = _window_class_u32(eff_hwnd, user32=dh._user32, class_getter=cls_getter) if eff_hwnd else ""
        is_chromium = bool(eff_hwnd and _is_chromium_window(win_cls, ""))
        uia_ptr = int(getattr(self, "_uia_ptr", 0) or 0)

        # 1. 若步骤携带 element_id 且同时具备非空 snapshot_version 且 hwnd 严格匹配，才按快照引用定位（禁止回落最新快照）
        if uia_ptr and element_id and snapshot_version and eff_hwnd and hasattr(self, "_find_element_by_ref"):
            snaps = getattr(self, "_snapshots", None) or {}
            snap = snaps.get(snapshot_version)
            snap_el = None
            if isinstance(snap, dict) and int(snap.get("hwnd") or 0) == int(eff_hwnd):
                snap_el = (snap.get("controls") or {}).get(element_id)
            if isinstance(snap_el, dict):
                root_ptr = ctypes.c_void_p()
                try:
                    hr_r = dh._vtbl_call(
                        uia_ptr, 6, ctypes.c_long,
                        [wt.HWND, ctypes.POINTER(ctypes.c_void_p)],
                        int(snap_el.get("sourceHwnd") or eff_hwnd), ctypes.byref(root_ptr),
                    )
                    if hr_r == 0 and root_ptr.value:
                        target_ptr = 0
                        try:
                            target_ptr = self._find_element_by_ref(
                                root_ptr.value,
                                runtime_id=snap_el.get("runtimeId"),
                                aid=snap_el.get("aid", ""),
                                name=snap_el.get("name", ""),
                                role=snap_el.get("role", ""),
                            )
                            if target_ptr:
                                txt, method = self._read_uia_element_text(
                                    target_ptr, expected, hwnd=eff_hwnd, is_chromium=is_chromium,
                                )
                                if txt is not None:
                                    return txt, method
                        finally:
                            if target_ptr:
                                dh._com_release(target_ptr)
                            dh._com_release(root_ptr)
                except Exception:
                    if root_ptr.value:
                        dh._com_release(root_ptr)

        # 2. UIA GetFocusedElement (slot 8) + 窗口归属核验
        if uia_ptr:
            focused_ptr = ctypes.c_void_p()
            try:
                hr_f = dh._vtbl_call(
                    uia_ptr, 8, ctypes.c_long,
                    [ctypes.POINTER(ctypes.c_void_p)],
                    ctypes.byref(focused_ptr),
                )
                if hr_f == 0 and focused_ptr.value:
                    try:
                        if not eff_hwnd or self._uia_element_belongs_to_hwnd(focused_ptr.value, eff_hwnd):
                            txt, method = self._read_uia_element_text(
                                focused_ptr.value, expected, hwnd=eff_hwnd, is_chromium=is_chromium,
                            )
                            if txt is not None:
                                return txt, method
                    finally:
                        dh._com_release(focused_ptr)
            except Exception:
                if focused_ptr.value:
                    dh._com_release(focused_ptr)

        # 3. 标准 Win32 Edit / RichEdit 控件 WM_GETTEXT 读回
        if eff_hwnd:
            edit_txt = read_edit_control_text(
                eff_hwnd,
                user32=dh._user32,
                class_getter=cls_getter,
            )
            if edit_txt is not None:
                return edit_txt, "wm_gettext"

        return None, ""

    def _show_background_hud(self, hwnd: int | None, verb: str = "后台操作中", *, title: str = "", ttl_sec: float = 6.0) -> None:
        hud = getattr(self, "_hud", None)
        if hud is not None:
            try:
                t = str(title or (_dh()._window_title(hwnd) if hwnd else "") or "").strip()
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
        brake_status: dict | None = None,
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
                eff_brake = brake_status
                if eff_brake is None:
                    coop_obj = getattr(self, "_coop", None)
                    if coop_obj is not None and hasattr(coop_obj, "brake_status"):
                        st_b = coop_obj.brake_status()
                        if isinstance(st_b, dict) and not st_b.get("hookHealthy", True):
                            eff_brake = st_b
                if isinstance(eff_brake, dict):
                    payload["brakeMode"] = str(eff_brake.get("brakeMode") or _COOP.BRAKE_MODE_HOOK)
                    payload["hookHealthy"] = bool(eff_brake.get("hookHealthy", True))
                    if eff_brake.get("brakeDegradedWarning"):
                        payload["brakeDegradedWarning"] = str(eff_brake["brakeDegradedWarning"])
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
            mrect = _dh()._window_rect(mon_hwnd)
            mw, mh = max(120, mrect[2]), max(80, mrect[3])
            vx = int(_dh()._user32.GetSystemMetrics(76) or 0)
            vy = int(_dh()._user32.GetSystemMetrics(77) or 0)
            vw = max(800, int(_dh()._user32.GetSystemMetrics(78) or _dh()._user32.GetSystemMetrics(0) or 1280))
            vh = max(600, int(_dh()._user32.GetSystemMetrics(79) or _dh()._user32.GetSystemMetrics(1) or 720))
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
            ok = bool(_dh()._user32.SetWindowPos(mon_hwnd, wt.HWND(0), int(best[0]), int(best[1]), 0, 0, 0x0010 | 0x0001 | 0x0004))
            if ok:
                time.sleep(0.025)
            return ok
        except Exception:
            return False

    def _check_point_occlusion(self, hwnd: int | None, abs_x: int, abs_y: int) -> dict | None:
        """点前硬核验：综合 WindowFromPoint（中心+紧邻四点）与 Z 序可见边框核查目标落点是否真正暴露给 hwnd；若是自家监看小窗则自动让位，其余遮挡直接拒点且 0 碰鼠标。"""
        if not IS_WINDOWS or not hwnd:
            return None
        if _dh()._user32.IsIconic(hwnd):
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
        wr = _dh()._window_rect(int(hwnd))
        probe_pts = [(ax, ay)]
        if wr[2] > 12 and wr[3] > 12:
            for dx, dy in ((-3, -3), (3, -3), (-3, 3), (3, 3)):
                nx = max(wr[0] + 1, min(wr[0] + wr[2] - 2, ax + dx))
                ny = max(wr[1] + 1, min(wr[1] + wr[3] - 2, ay + dy))
                if (nx, ny) not in probe_pts:
                    probe_pts.append((nx, ny))

        def _detect_occluder() -> tuple[int, str]:
            # 1. 先检查 Z 序上方的真实可见窗口（防 Electron/自绘窗上沿边框绕过单点 WindowFromPoint）
            z_occ = _dh()._find_occluding_window_in_zorder(int(hwnd), ax, ay)
            if z_occ:
                return z_occ, _dh()._window_title(z_occ)
            # 2. 再检查中心点与紧邻四点的命中归属
            for px, py in probe_pts:
                if not _point_belongs_to_hwnd(int(hwnd), px, py):
                    h_at = int(_dh()._user32.WindowFromPoint(wt.POINT(px, py)) or 0)
                    root_at = int(_dh()._user32.GetAncestor(h_at, GA_ROOT) or h_at) if h_at else 0
                    if root_at and root_at != int(hwnd):
                        return root_at, _dh()._window_title(root_at)
                    return h_at, (_dh()._window_title(h_at) if h_at else "")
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
        if not IS_WINDOWS or not hwnd or not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", inputOccupied=False, error="目标窗口已关闭")
        if _dh()._user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", inputOccupied=False, error="目标窗口已最小化，无法滚动")
        w_rect = _dh()._window_rect(hwnd)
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

        sent = _COOP.send_background_wheel(hwnd, abs_x, abs_y, signed_delta, user32=_dh()._user32)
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
        is_chromium_win = _is_chromium_window(_dh()._window_class(hwnd), "")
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

        if hwnd and hasattr(self, "invalidate_uia_cache"):
            self.invalidate_uia_cache(int(hwnd))

        bg_supported = getattr(self, "_bg_wheel_supported_keys", None)
        if isinstance(bg_supported, set) and not is_chromium_win:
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
            title=_dh()._window_title(hwnd),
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
            return dict(ok=False, errorCode="stale_snapshot", staleSnapshot=True, inputOccupied=False,
                        error="目标窗口的快照已失效，请重新观测后再执行。")
        snap_size = snap.get("windowSize")
        if not isinstance(snap_size, list) or len(snap_size) != 2:
            return None
        w_rect = _dh()._window_rect(hwnd)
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

    def _inspect_popup_menus(self, hwnd: int, before_popups: set[int]) -> tuple[list[int], list[dict]]:
        """右键弹出后在当前前台借用内探测同进程新浮窗菜单并提取可点菜单项（返回屏幕坐标系）。"""
        new_popups: list[int] = []
        for poll_i in range(9):
            after = _dh()._visible_same_pid_popups(hwnd)
            new_popups = [p for p in after if p not in before_popups]
            if new_popups:
                break
            if poll_i < 8:
                time.sleep(0.055)

        items: list[dict] = []
        ocr_worker = getattr(self, "_ocr", None)
        if new_popups:
            # 稍等弹窗完成首帧自绘（如微信/Qt 菜单淡入）
            time.sleep(0.05)
            for pop_hwnd in new_popups[:3]:
                prc = _dh()._window_rect(pop_hwnd)
                px, py, pw, ph = prc[0], prc[1], prc[2], prc[3]
                if pw < 20 or ph < 16:
                    continue
                cap = self._capture_single_window_png(pop_hwnd, None, zoom_scale=1.0, include_raw_png=True)
                pop_png = cap.pop("_orig_png", b"") if isinstance(cap, dict) and cap.get("ok") else b""
                if pop_png and ocr_worker is not None:
                    scale = _choose_ocr_scale(pw, ph, is_region=True)
                    ocr_res = ocr_worker.recognize_png(pop_png, offset_xy=(0, 0), scale=scale)
                    if ocr_res.get("ok"):
                        for ln in ocr_res.get("lines") or []:
                            lb = ln.get("bounds") or [0, 0, 1, 1]
                            lc = ln.get("center") or [lb[0] + lb[2] // 2, lb[1] + lb[3] // 2]
                            words_abs = []
                            for w_it in ln.get("words") or []:
                                wb = w_it.get("bounds") or [0, 0, 1, 1]
                                words_abs.append({
                                    "text": w_it.get("text") or "",
                                    "bounds": [px + int(wb[0]), py + int(wb[1]), int(wb[2]), int(wb[3])],
                                })
                            items.append({
                                "id": f"pop_{pop_hwnd}_{len(items)}",
                                "text": ln["text"],
                                "source": "popup_ocr",
                                "popupHwnd": int(pop_hwnd),
                                "bounds": [px + int(lb[0]), py + int(lb[1]), int(lb[2]), int(lb[3])],
                                "center": [px + int(lc[0]), py + int(lc[1])],
                                "words": words_abs,
                            })
        if not items and ocr_worker is not None:
            # 兜底：部分 Electron/Web 应用把右键菜单画在主窗口 DOM 内（无独立 WS_POPUP）
            wrc = _dh()._window_rect(hwnd)
            wx, wy, ww, wh = wrc[0], wrc[1], wrc[2], wrc[3]
            cap_main = self._capture_single_window_png(hwnd, None, zoom_scale=1.0, include_raw_png=True)
            main_png = cap_main.pop("_orig_png", b"") if isinstance(cap_main, dict) and cap_main.get("ok") else b""
            if main_png:
                ocr_res = ocr_worker.recognize_png(main_png, offset_xy=(0, 0), scale=_choose_ocr_scale(ww, wh, is_region=False))
                if ocr_res.get("ok"):
                    for ln in ocr_res.get("lines") or []:
                        lb = ln.get("bounds") or [0, 0, 1, 1]
                        lc = ln.get("center") or [lb[0] + lb[2] // 2, lb[1] + lb[3] // 2]
                        words_abs = []
                        for w_it in ln.get("words") or []:
                            wb = w_it.get("bounds") or [0, 0, 1, 1]
                            words_abs.append({
                                "text": w_it.get("text") or "",
                                "bounds": [wx + int(wb[0]), wy + int(wb[1]), int(wb[2]), int(wb[3])],
                            })
                        items.append({
                            "id": f"win_{len(items)}",
                            "text": ln["text"],
                            "source": "window_ocr",
                            "popupHwnd": int(hwnd),
                            "bounds": [wx + int(lb[0]), wy + int(lb[1]), int(lb[2]), int(lb[3])],
                            "center": [wx + int(lc[0]), wy + int(lc[1])],
                            "words": words_abs,
                        })
        return new_popups, items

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
        if hwnd and not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if hwnd:
            pid = wt.DWORD(0)
            _dh()._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if bool(_dh()._is_process_elevated(int(pid.value))) and not self._self_elevated:
                return dict(ok=False, errorCode="elevated_target", inputOccupied=False,
                            error="目标窗口为管理员权限，需经用户同意并通过原生 UAC 提权助手后再输入。")

        resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
        if resized_err is not None:
            return resized_err

        effective_steps = [dict(s) if isinstance(s, dict) else s for s in (steps or [])]
        # 执行前全量预校验所有步骤动作与按键名，杜绝后置步骤报错时前半截已落地修改界面
        _SUPPORTED_INPUT_KINDS = frozenset({
            "move", "click", "click_at", "double_click", "right_click",
            "drag", "scroll_at", "type_text", "paste_text", "verify_input_text",
            "click_menu_item", "keypress", "wait_ms", "assert_changed",
        })
        for pre_i, pre_s in enumerate(effective_steps):
            if not isinstance(pre_s, dict):
                return dict(
                    ok=False, errorCode="invalid_step", completedStepIndex=0, failedStepIndex=pre_i,
                    totalSteps=len(effective_steps), error=f"第 {pre_i + 1} 步必须是对象，未执行任何动作。",
                )
            pk = str(pre_s.get("action") or pre_s.get("type") or "").strip().lower()
            if pk not in _SUPPORTED_INPUT_KINDS:
                return dict(
                    ok=False, errorCode="unsupported_input_step", completedStepIndex=0, failedStepIndex=pre_i,
                    totalSteps=len(effective_steps),
                    error=f"第 {pre_i + 1} 步动作不受支持：{pk}（执行前已拦截，未执行任何动作）",
                )
            if pk == "keypress":
                pre_combo = [tok.strip().lower() for tok in str(pre_s.get("key") or pre_s.get("keys") or "").split("+") if tok.strip()]
                if not [VK_MAP[k] for k in pre_combo if k in VK_MAP]:
                    return dict(
                        ok=False, errorCode="unknown_key", completedStepIndex=0, failedStepIndex=pre_i,
                        totalSteps=len(effective_steps),
                        error=f"第 {pre_i + 1} 步未识别按键：{pre_s.get('key') or pre_s.get('keys')}（执行前已拦截，未执行任何动作）",
                    )
        coop = self._get_coop() if cooperative else None
        target_title = _dh()._window_title(hwnd) if (cooperative and hwnd) else ""
        needs_fg_initially = bool(cooperative and auto_foreground and hwnd and int(_dh()._user32.GetForegroundWindow() or 0) != int(hwnd))
        first_notice_ms = 0
        if cooperative and coop is not None:
            if notice_ms is not None:
                first_notice_ms = max(0, int(notice_ms))
            elif needs_fg_initially or coop.needs_pre_notice():
                first_notice_ms = _COOP.DEFAULT_NOTICE_MS

        # 若非协作模式，保留原有的毫秒级按住检测（兼顾既有单元测试语义）
        if not cooperative and check_active_user_input:
            for vk in (0x01, 0x02, 0x10, 0x11, 0x12):  # LBUTTON, RBUTTON, SHIFT, CTRL, ALT
                if _dh()._user32.GetAsyncKeyState(vk) & 0x8000:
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
            wr = _dh()._window_rect(hwnd) if relative_to_window else [0, 0, 0, 0]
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
                will_take_fg = bool(auto_foreground and hwnd and int(_dh()._user32.GetForegroundWindow() or 0) != int(hwnd))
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
                if hwnd and not _dh()._user32.IsWindow(hwnd):
                    _clear_coop_state()
                    return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
                resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
                if resized_err is not None:
                    _clear_coop_state()
                    return resized_err

            attempt += 1
            fg_before = int(_dh()._user32.GetForegroundWindow() or 0) if (restore_focus or cooperative or auto_foreground) else 0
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
                _COOP.activate_window_briefly(hwnd, user32=_dh()._user32, kernel32=_kernel32)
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
            has_orig_cursor = bool(restore_cursor and _dh()._user32.GetCursorPos(ctypes.byref(orig_cursor)))
            w_rect = _dh()._window_rect(hwnd) if (hwnd and relative_to_window) else [0, 0, 0, 0]

            # 协作或允许自动切前台模式下，若待执行步骤含键盘输入且目标尚未在前台，先礼貌切焦给目标窗
            if (cooperative or auto_foreground) and hwnd and start_idx < len(effective_steps):
                first_k = str((effective_steps[start_idx] or {}).get("action") or (effective_steps[start_idx] or {}).get("type") or "").lower()
                has_kb_step = any(
                    isinstance(st, dict)
                    and str(st.get("action") or st.get("type") or "").lower() in {"type_text", "keypress"}
                    for st in effective_steps[start_idx:]
                )
                if (first_k in {"type_text", "keypress"} or (auto_foreground and has_kb_step)) and int(_dh()._user32.GetForegroundWindow() or 0) != hwnd:
                    _COOP.activate_window_briefly(hwnd, user32=_dh()._user32, kernel32=_kernel32)

            def _xy(step: dict, kx: str = "x", ky: str = "y") -> tuple[int, int]:
                return int(w_rect[0] + int(step[kx])), int(w_rect[1] + int(step[ky]))

            abort_ev = threading.Event()
            abort_reason = ""
            # Windows 可能把用户的鼠标和 Esc 也标成注入事件。
            # 只忽略本次 SendInput 在 dwExtraInfo 中带回的标记。
            input_tag = (uuid.uuid4().int & 0xFFFFFFFF) or 1
            sent_any = False
            brake_monitor: _COOP.PhysicalBrakeMonitor | None = None
            brake_status_final: dict | None = None

            def stop(reason: str) -> None:
                nonlocal abort_reason
                if not abort_ev.is_set():
                    abort_reason = reason
                    abort_ev.set()

            def _on_brake_degraded(st: dict) -> None:
                coop_rec = coop if coop is not None else getattr(self, "_coop", None)
                if coop_rec is not None and hasattr(coop_rec, "record_brake_status"):
                    coop_rec.record_brake_status(st)
                if cooperative and status_path:
                    t_s = target_title[:10].strip()
                    lbl_d = f"{t_s} 前台操作中" if t_s else "前台操作中"
                    self._emit_coop_status(hwnd, status_path, "borrowing", lbl_d, brake_status=st)

            def _make_brake_meta(st: dict | None) -> dict:
                if not isinstance(st, dict):
                    return {}
                meta: dict = {
                    "brakeMode": str(st.get("brakeMode") or _COOP.BRAKE_MODE_HOOK),
                    "hookHealthy": bool(st.get("hookHealthy", True)),
                }
                if not meta["hookHealthy"]:
                    meta["brakeDegradedWarning"] = str(st.get("brakeDegradedWarning") or _COOP.BRAKE_DEGRADED_WARNING)
                    if st.get("degradedReason"):
                        meta["brakeDegradedReason"] = str(st["degradedReason"])
                return meta

            def send_mouse(x: int, y: int, flags: int, wheel: int = 0) -> None:
                nonlocal sent_any
                if abort_ev.is_set() and not (flags & (MOUSEEVENTF_LEFTUP | MOUSEEVENTF_RIGHTUP)):
                    return
                vx = _dh()._user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
                vy = _dh()._user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
                vw = max(1, _dh()._user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
                vh = max(1, _dh()._user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
                nx = int(round((x - vx) * 65535.0 / max(1, vw - 1)))
                ny = int(round((y - vy) * 65535.0 / max(1, vh - 1)))
                inp = INPUT()
                inp.type = INPUT_MOUSE
                flags |= MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
                inp.u.mi = MOUSEINPUT(nx, ny, wheel & 0xFFFFFFFF, flags, 0, input_tag)
                is_btn_down = bool(flags & (MOUSEEVENTF_LEFTDOWN | MOUSEEVENTF_RIGHTDOWN | MOUSEEVENTF_MIDDLEDOWN))
                is_btn_up = bool(flags & (MOUSEEVENTF_LEFTUP | MOUSEEVENTF_RIGHTUP | MOUSEEVENTF_MIDDLEUP))
                if brake_monitor is not None:
                    brake_monitor.begin_synthetic_input(
                        "mouse",
                        expected_cursor=(x, y),
                        mouse_button_down=is_btn_down,
                        mouse_button_up=is_btn_up,
                    )
                sent_any = True
                ok_send = bool(_dh()._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
                if brake_monitor is not None:
                    brake_monitor.end_synthetic_input(
                        "mouse",
                        sent_ok=ok_send,
                        expected_cursor=(x, y),
                        mouse_button_down=is_btn_down,
                        mouse_button_up=is_btn_up,
                    )
                if not ok_send:
                    stop("input_failed")

            def _ensure_target_focused_for_keyboard() -> bool:
                """发送任何键盘按键前硬核验目标窗口已获得前台焦点（允许点击后短暂切换沉淀），杜绝误打字到其他应用。"""
                if not hwnd:
                    return True
                if int(_dh()._user32.GetForegroundWindow() or 0) == hwnd:
                    return True
                deadline_fg = time.monotonic() + 0.12
                while time.monotonic() < deadline_fg:
                    if abort_ev.is_set():
                        return False
                    if int(_dh()._user32.GetForegroundWindow() or 0) == hwnd:
                        return True
                    abort_ev.wait(0.015)
                if int(_dh()._user32.GetForegroundWindow() or 0) != hwnd:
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
                    if hwnd and _dh()._user32.GetForegroundWindow() != hwnd:
                        stop("target_focus_lost")
                        return False
                if brake_monitor is not None:
                    brake_monitor.begin_synthetic_input("keyboard", vk=vk, key_up=up)
                sent_any = True
                ok_send = bool(_dh()._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT)))
                if brake_monitor is not None:
                    brake_monitor.end_synthetic_input("keyboard", sent_ok=ok_send, vk=vk, key_up=up)
                if not ok_send:
                    stop("input_failed")
                    return False
                return True

            if enable_physical_brake:
                dh_mod = _dh()
                brake_monitor = _COOP.PhysicalBrakeMonitor(
                    input_tag=input_tag,
                    on_abort=stop,
                    on_degrade=_on_brake_degraded,
                    user32=dh_mod._user32,
                    kernel32=getattr(dh_mod, "_kernel32", _kernel32),
                )
                init_brake_st = brake_monitor.start()
                coop_rec = coop if coop is not None else getattr(self, "_coop", None)
                if coop_rec is not None and hasattr(coop_rec, "record_brake_status"):
                    coop_rec.record_brake_status(init_brake_st)

            held_vks: list[int] = []
            held_mouse_up: int | None = None
            completed = start_idx
            current_idx = start_idx
            step_mutated = False
            partial_text_sent = False
            invalid_step_err: dict | None = None
            extra_result: dict = {}
            last_before_popups: set[int] = set()
            borrow_t0 = time.monotonic()
            has_assert_changed = bool(hwnd) and any(
                isinstance(s, dict) and str(s.get("action") or s.get("type") or "").lower() == "assert_changed"
                for s in effective_steps[start_idx:]
            )
            assert_base_png = b""
            assert_base_hash = ""

            def _capture_assert_frame(reg_bounds=None) -> tuple[bytes, str]:
                if not hwnd:
                    return b"", ""
                try:
                    c_res = self._capture_single_window_png(
                        int(hwnd),
                        (list(reg_bounds) if isinstance(reg_bounds, (list, tuple)) and len(reg_bounds) == 4 else None),
                        zoom_scale=1.0,
                        include_raw_png=True,
                    )
                    if isinstance(c_res, dict) and c_res.get("ok"):
                        png_b = c_res.pop("_orig_png", b"")
                        h_str = str(c_res.get("frameHash") or (_OCR.compute_frame_hash(png_b) if png_b else ""))
                        return png_b, h_str
                except Exception:
                    pass
                return b"", ""

            if has_assert_changed:
                assert_base_png, assert_base_hash = _capture_assert_frame()

            def _send_chord(vks_seq: list[int], hold_sec: float = 0.015) -> bool:
                nonlocal step_mutated
                use_ime_guard = _should_temporarily_switch_ime(vks_seq)
                ime_ctx = self._temporary_english_ime(hwnd) if use_ime_guard else contextlib.nullcontext()
                with ime_ctx as ime_info:
                    if isinstance(ime_info, dict) and ime_info.get("switched"):
                        extra_result["imeSwitchedForKeys"] = True
                    pressed: list[int] = []
                    try:
                        for vk_i in vks_seq:
                            if not send_key(vk_i):
                                return False
                            step_mutated = True
                            pressed.append(vk_i)
                            held_vks.append(vk_i)
                        abort_ev.wait(hold_sec)
                    finally:
                        while pressed:
                            rv = pressed.pop()
                            if rv in held_vks:
                                held_vks.remove(rv)
                            send_key(rv, up=True)
                return not abort_ev.is_set()

            try:
                for idx in range(start_idx, len(effective_steps)):
                    if abort_ev.is_set():
                        break
                    current_idx = idx
                    step_mutated = False
                    step = effective_steps[idx]
                    kind = str(step.get("action") or step.get("type") or "").lower()
                    if has_assert_changed and kind in {
                        "click", "click_at", "double_click", "right_click",
                        "drag", "scroll_at", "type_text", "paste_text", "keypress", "click_menu_item",
                    }:
                        # 若后续紧跟 assert_changed，按相同 region_bounds 在动作前抓取基线帧供毫秒级视觉变化断言
                        next_assert = next(
                            (
                                s for s in effective_steps[idx + 1: idx + 3]
                                if isinstance(s, dict) and str(s.get("action") or s.get("type") or "").lower() == "assert_changed"
                            ),
                            None,
                        )
                        if next_assert is not None or not assert_base_png:
                            assert_base_png, assert_base_hash = _capture_assert_frame(
                                next_assert.get("region_bounds") if isinstance(next_assert, dict) else None
                            )
                    if kind == "move":
                        x, y = _xy(step)
                        send_mouse(x, y, MOUSEEVENTF_MOVE)
                    elif kind in {"click", "click_at", "double_click", "right_click"}:
                        if kind == "right_click" and hwnd and any(
                            str(s.get("action") or s.get("type") or "").lower() == "click_menu_item"
                            for s in effective_steps[idx + 1:]
                        ):
                            last_before_popups = set(_dh()._visible_same_pid_popups(int(hwnd)))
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
                        # Qt/微信/Electron 列表对单发大 delta 往往只当 1 格处理；拆分为多发标准 120 单位脉冲
                        if abs(delta) > 120:
                            sign = 1 if delta > 0 else -1
                            rem = abs(delta)
                            ticks: list[int] = []
                            while rem > 0 and len(ticks) < 10:
                                chunk = min(120, rem)
                                ticks.append(sign * chunk)
                                rem -= chunk
                            if rem > 0 and ticks:
                                ticks[-1] += sign * rem
                            for t_i, t_delta in enumerate(ticks):
                                if abort_ev.is_set():
                                    break
                                send_mouse(x, y, MOUSEEVENTF_WHEEL, wheel=t_delta)
                                if t_i + 1 < len(ticks):
                                    abort_ev.wait(0.014)
                        else:
                            send_mouse(x, y, MOUSEEVENTF_WHEEL, wheel=delta)
                    elif kind in {"type_text", "paste_text"}:
                        if not _ensure_target_focused_for_keyboard():
                            break
                        if bool(step.get("select_all", False)):
                            if not _send_chord([VK_MAP["ctrl"], VK_MAP["a"]], hold_sec=0.015):
                                break
                            abort_ev.wait(0.035)
                            if abort_ev.is_set():
                                break
                        txt = str(step.get("text") or "")
                        method = "paste" if kind == "paste_text" else str(step.get("input_method") or "auto").strip().lower()
                        used_paste = False
                        if txt and _should_use_paste(txt, method):
                            dh = _dh()
                            u32 = dh._user32
                            k32 = getattr(dh, "_kernel32", _kernel32)
                            use_legacy_clip = (
                                getattr(dh, "_clipboard_get_text", _clipboard_get_text) is not _clipboard_get_text
                                or getattr(dh, "_clipboard_set_text", _clipboard_set_text) is not _clipboard_set_text
                            )
                            orig_clip: str | None = None
                            orig_snap: dict | None = None
                            if use_legacy_clip:
                                orig_clip = dh._clipboard_get_text()
                                set_ok = bool(dh._clipboard_set_text(txt))
                            else:
                                orig_snap = clipboard_backup(user32=u32, kernel32=k32)
                                set_ok = orig_snap is not None and _clipboard_set_text(txt, user32=u32, kernel32=k32, backup=orig_snap)
                                if set_ok and orig_snap["writtenSeq"] != clipboard_sequence_number(u32):
                                    set_ok = False
                                if not set_ok and ("\n" in txt or "\r" in txt):
                                    invalid_step_err = dict(ok=False, errorCode="clipboard_unavailable",
                                                            error="无法安全暂存剪贴板，已停止多行输入以避免误发回车。")
                                    break
                            if set_ok:
                                written_seq = None if use_legacy_clip else orig_snap["writtenSeq"]
                                paste_sent = False
                                external_changed = False
                                try:
                                    if _send_chord([VK_MAP["ctrl"], VK_MAP["v"]], hold_sec=0.018):
                                        paste_sent = True
                                        win_cls_p = _window_class_u32(hwnd, user32=u32, class_getter=self._class_getter_override()) if hwnd else ""
                                        is_chr = bool(hwnd and _is_chromium_window(win_cls_p, ""))
                                        min_wait = (
                                            CLIPBOARD_PASTE_LONG_SETTLE_SEC
                                            if (is_chr or len(txt) >= 500)
                                            else CLIPBOARD_PASTE_MIN_SETTLE_SEC
                                        )
                                        wait_info = clipboard_wait_after_paste(
                                            written_seq,
                                            user32=u32,
                                            abort_ev=abort_ev,
                                            min_wait_sec=min_wait,
                                        )
                                        external_changed = bool(wait_info.get("externalChange"))
                                        if not abort_ev.is_set():
                                            used_paste = True
                                            extra_result["inputMethodUsed"] = "paste"
                                    elif abort_ev.is_set():
                                        partial_text_sent = True
                                finally:
                                    if use_legacy_clip:
                                        if orig_clip is not None:
                                            dh._clipboard_set_text(orig_clip)
                                    elif orig_snap is not None:
                                        if external_changed:
                                            extra_result["clipboardRestoreSkipped"] = "clipboard_changed_externally"
                                        else:
                                            if not paste_sent:
                                                clipboard_wait_after_paste(
                                                    written_seq,
                                                    user32=u32,
                                                    min_wait_sec=0.0,
                                                    max_wait_sec=0.25,
                                                )
                                            rest_res = clipboard_restore(orig_snap, u32, k32, expected_seq=written_seq)
                                            if rest_res.get("abortedReason") == "clipboard_changed_externally":
                                                extra_result["clipboardRestoreSkipped"] = "clipboard_changed_externally"
                        if not used_paste and not abort_ev.is_set():
                            sent_chars = 0
                            for ch in txt:
                                if ch == "\r":
                                    continue
                                if ch == "\n":
                                    if not send_key(0x0D, 0):
                                        break
                                    sent_chars += 1
                                    step_mutated = True
                                    send_key(0x0D, 0, up=True)
                                    continue
                                aborted_char = False
                                for cu in _utf16_code_units(ch):
                                    if not send_key(0, cu):
                                        aborted_char = True
                                        break
                                    sent_chars += 1
                                    step_mutated = True
                                    send_key(0, cu, up=True)
                                if aborted_char:
                                    break
                            if abort_ev.is_set() and sent_chars > 0:
                                partial_text_sent = True
                            elif txt:
                                extra_result.setdefault("inputMethodUsed", "keys")
                    elif kind == "verify_input_text":
                        if not _ensure_target_focused_for_keyboard():
                            break
                        expected_txt = str(step.get("expected") if step.get("expected") is not None else (step.get("text") or ""))
                        exp_norm = expected_txt.replace("\r\n", "\n").replace("\r", "\n")
                        is_term, term_cls = self._is_terminal_target(hwnd)

                        # 优先走非破坏性读回（UIA ValuePattern -> UIA TextPattern -> 标准 Edit WM_GETTEXT）
                        non_dest_txt, readback_method = self._read_input_text_non_destructive(
                            hwnd,
                            expected_txt,
                            element_id=str(step.get("element_id") or ""),
                            snapshot_version=snapshot_version,
                        )
                        if abort_ev.is_set():
                            break
                        if non_dest_txt is not None:
                            act_norm = non_dest_txt.replace("\r\n", "\n").replace("\r", "\n")
                            matched = (act_norm == exp_norm)
                            if not matched and is_term and readback_method == "uia_text" and exp_norm.strip():
                                matched = act_norm.rstrip().endswith(exp_norm.rstrip())
                            if not matched:
                                invalid_step_err = dict(
                                    ok=False,
                                    status="input_verification_failed",
                                    errorCode="input_verification_failed",
                                    inputVerified=False,
                                    verificationReason="text_mismatch",
                                    readbackMethod=readback_method,
                                    expectedText=expected_txt,
                                    actualText=non_dest_txt,
                                    completedStepIndex=completed,
                                    totalSteps=len(effective_steps),
                                    error=(
                                        f"发送前读回核对不一致（期望「{expected_txt[:60]}」，实际「{non_dest_txt[:60]}」），"
                                        "已拦截回车避免发出串字或夹带旧草稿的消息。"
                                    ),
                                )
                                break
                            extra_result["inputVerified"] = True
                            extra_result["readbackMethod"] = readback_method
                        elif is_term:
                            # 终端/控制台窗口严格禁止 Ctrl+A / Ctrl+C 剪贴板读回（Ctrl+C 会发送 SIGINT 中断进程！）
                            invalid_step_err = dict(
                                ok=False,
                                status="clipboard_readback_skipped_terminal",
                                errorCode="clipboard_readback_skipped_terminal",
                                inputVerified=False,
                                verificationSkipped=True,
                                clipboardReadbackSkipped=True,
                                readbackMethod="skipped_terminal",
                                verificationReason="terminal_clipboard_readback_skipped",
                                terminalWindowClass=term_cls,
                                expectedText=expected_txt,
                                actualText=None,
                                completedStepIndex=completed,
                                totalSteps=len(effective_steps),
                                error=(
                                    f"目标窗口为终端/控制台类（{term_cls}）且 UIA/原生文本读回不可用；"
                                    "已严格禁止发送 Ctrl+A/Ctrl+C 剪贴板读回以避免误发 SIGINT 中断进程。"
                                ),
                            )
                            break
                        else:
                            # 非终端且无 UIA/WM_GETTEXT 时才回退到全格式备份的剪贴板读回
                            dh = _dh()
                            u32 = dh._user32
                            k32 = getattr(dh, "_kernel32", _kernel32)
                            use_legacy_clip = (
                                getattr(dh, "_clipboard_get_text", _clipboard_get_text) is not _clipboard_get_text
                                or getattr(dh, "_clipboard_set_text", _clipboard_set_text) is not _clipboard_set_text
                            )
                            sentinel = f"__MODOT_VERIFY_{uuid.uuid4().hex[:12]}__"
                            orig_clip_v: str | None = None
                            orig_snap_v: dict | None = None
                            expected_restore_seq: int | None = None
                            actual_txt: str | None = None
                            try:
                                if use_legacy_clip:
                                    orig_clip_v = dh._clipboard_get_text()
                                    set_sent_ok = bool(dh._clipboard_set_text(sentinel))
                                else:
                                    orig_snap_v = clipboard_backup(user32=u32, kernel32=k32)
                                    set_sent_ok = orig_snap_v is not None and _clipboard_set_text(sentinel, user32=u32, kernel32=k32, backup=orig_snap_v)
                                    if set_sent_ok:
                                        expected_restore_seq = orig_snap_v["writtenSeq"]
                                        set_sent_ok = expected_restore_seq == clipboard_sequence_number(u32)
                                if not set_sent_ok:
                                    invalid_step_err = dict(
                                        ok=False,
                                        status="input_verification_failed",
                                        errorCode="input_verification_failed",
                                        inputVerified=False,
                                        verificationReason="clipboard_unavailable",
                                        expectedText=expected_txt,
                                        completedStepIndex=completed,
                                        totalSteps=len(effective_steps),
                                        error="发送前无法打开剪贴板做输入框读回核对，已拦截回车避免误发。",
                                    )
                                    break
                                if not _send_chord([VK_MAP["ctrl"], VK_MAP["a"]], hold_sec=0.015):
                                    break
                                abort_ev.wait(0.045)
                                if abort_ev.is_set():
                                    break
                                if not _send_chord([VK_MAP["ctrl"], VK_MAP["c"]], hold_sec=0.015):
                                    break
                                if not use_legacy_clip and expected_restore_seq is not None:
                                    copy_deadline = time.monotonic() + 0.14
                                    while not abort_ev.is_set():
                                        cur_seq_c = clipboard_sequence_number(user32=u32)
                                        if cur_seq_c is not None and cur_seq_c != expected_restore_seq and not clipboard_open_window(u32):
                                            break
                                        if time.monotonic() >= copy_deadline:
                                            break
                                        abort_ev.wait(0.015)
                                else:
                                    abort_ev.wait(0.075)
                                if abort_ev.is_set():
                                    break
                                if use_legacy_clip:
                                    actual_txt = dh._clipboard_get_text()
                                else:
                                    actual_txt = _clipboard_get_text(user32=u32, kernel32=k32)
                                    post_copy_seq = clipboard_sequence_number(user32=u32)
                                    if post_copy_seq is not None:
                                        expected_restore_seq = post_copy_seq
                            finally:
                                if use_legacy_clip:
                                    if orig_clip_v is not None:
                                        dh._clipboard_set_text(orig_clip_v)
                                elif orig_snap_v is not None and "writtenSeq" in orig_snap_v:
                                    rest_v = clipboard_restore(orig_snap_v, u32, k32, expected_seq=expected_restore_seq)
                                    if rest_v.get("abortedReason") == "clipboard_changed_externally":
                                        extra_result["clipboardRestoreSkipped"] = "clipboard_changed_externally"
                            if abort_ev.is_set():
                                break
                            if actual_txt is None or actual_txt == sentinel:
                                invalid_step_err = dict(
                                    ok=False,
                                    status="input_verification_failed",
                                    errorCode="input_verification_failed",
                                    inputVerified=False,
                                    verificationReason="focus_or_copy_failed",
                                    readbackMethod="clipboard",
                                    expectedText=expected_txt,
                                    actualText=None,
                                    completedStepIndex=completed,
                                    totalSteps=len(effective_steps),
                                    error="发送前读回输入框失败（复制结果未变化，输入框可能未获得焦点），已拦截回车避免误发。",
                                )
                                break
                            act_norm = actual_txt.replace("\r\n", "\n").replace("\r", "\n")
                            if act_norm != exp_norm:
                                invalid_step_err = dict(
                                    ok=False,
                                    status="input_verification_failed",
                                    errorCode="input_verification_failed",
                                    inputVerified=False,
                                    verificationReason="text_mismatch",
                                    readbackMethod="clipboard",
                                    expectedText=expected_txt,
                                    actualText=actual_txt,
                                    completedStepIndex=completed,
                                    totalSteps=len(effective_steps),
                                    error=(
                                        f"发送前读回核对不一致（期望「{expected_txt[:60]}」，实际「{actual_txt[:60]}」），"
                                        "已拦截回车避免发出串字或夹带旧草稿的消息。"
                                    ),
                                )
                                break
                            # 核对一致后按右方向键取消全选并将光标移到末尾，避免后续回车覆盖选中文本
                            _send_chord([VK_MAP["right"]], hold_sec=0.01)
                            extra_result["inputVerified"] = True
                            extra_result["readbackMethod"] = "clipboard"
                    elif kind == "click_menu_item":
                        target_item = str(step.get("text") or step.get("menu_item") or "").strip()
                        raw_before = step.get("before_popups")
                        before_pops = set(int(x) for x in raw_before) if raw_before is not None else set(last_before_popups)
                        new_pops, menu_items = self._inspect_popup_menus(int(hwnd or 0), before_pops)
                        extra_result["menuOpened"] = bool(new_pops or menu_items)
                        extra_result["menuItems"] = [
                            {"text": m["text"], "bounds": m["bounds"], "center": m["center"], "source": m["source"]}
                            for m in menu_items[:40]
                        ]
                        if new_pops:
                            extra_result["popupHwnds"] = new_pops
                        if target_item:
                            hits = _OCR.match_ocr_targets(menu_items, target_item, exact=bool(step.get("exact", False)))
                            if hits:
                                chosen_m = hits[0]
                                mx, my = int(chosen_m["center"][0]), int(chosen_m["center"][1])
                                send_mouse(mx, my, MOUSEEVENTF_MOVE)
                                if abort_ev.is_set():
                                    break
                                held_mouse_up = MOUSEEVENTF_LEFTUP
                                step_mutated = True
                                send_mouse(mx, my, MOUSEEVENTF_LEFTDOWN)
                                abort_ev.wait(0.015)
                                send_mouse(mx, my, MOUSEEVENTF_LEFTUP)
                                held_mouse_up = None
                                extra_result["clickedMenuItem"] = {
                                    "text": chosen_m["text"],
                                    "matchedText": chosen_m.get("matchedText") or target_item,
                                    "center": [mx, my],
                                    "bounds": chosen_m["bounds"],
                                    "source": chosen_m.get("source") or "",
                                }
                            else:
                                # 未找到目标菜单项时按 Esc 干净收起菜单，避免屏幕残留右键浮窗
                                if new_pops or menu_items:
                                    inp_esc_d = INPUT(type=INPUT_KEYBOARD)
                                    inp_esc_d.u.ki = KEYBDINPUT(0x1B, 0, 0, 0, input_tag)
                                    inp_esc_u = INPUT(type=INPUT_KEYBOARD)
                                    inp_esc_u.u.ki = KEYBDINPUT(0x1B, 0, KEYEVENTF_KEYUP, 0, input_tag)
                                    if brake_monitor is not None:
                                        brake_monitor.begin_synthetic_input("keyboard", vk=0x1B, key_up=False)
                                    ok_ed = bool(_dh()._user32.SendInput(1, ctypes.byref(inp_esc_d), ctypes.sizeof(INPUT)))
                                    if brake_monitor is not None:
                                        brake_monitor.end_synthetic_input("keyboard", sent_ok=ok_ed, vk=0x1B, key_up=False)
                                        brake_monitor.begin_synthetic_input("keyboard", vk=0x1B, key_up=True)
                                    ok_eu = bool(_dh()._user32.SendInput(1, ctypes.byref(inp_esc_u), ctypes.sizeof(INPUT)))
                                    if brake_monitor is not None:
                                        brake_monitor.end_synthetic_input("keyboard", sent_ok=ok_eu, vk=0x1B, key_up=True)
                                sample_txt = "、".join(m["text"] for m in menu_items[:10]) or "无"
                                invalid_step_err = dict(
                                    ok=False,
                                    status="menu_item_not_found",
                                    errorCode="menu_item_not_found",
                                    menuOpened=bool(new_pops or menu_items),
                                    menuItems=extra_result["menuItems"],
                                    completedStepIndex=completed,
                                    totalSteps=len(effective_steps),
                                    error=f"右键菜单中未找到「{target_item}」（当前可见项：{sample_txt}），已按 Esc 收起菜单。",
                                )
                                break
                        elif step.get("dismiss", True) and (new_pops or menu_items):
                            inp_esc_d = INPUT(type=INPUT_KEYBOARD)
                            inp_esc_d.u.ki = KEYBDINPUT(0x1B, 0, 0, 0, input_tag)
                            inp_esc_u = INPUT(type=INPUT_KEYBOARD)
                            inp_esc_u.u.ki = KEYBDINPUT(0x1B, 0, KEYEVENTF_KEYUP, 0, input_tag)
                            if brake_monitor is not None:
                                brake_monitor.begin_synthetic_input("keyboard", vk=0x1B, key_up=False)
                            ok_ed = bool(_dh()._user32.SendInput(1, ctypes.byref(inp_esc_d), ctypes.sizeof(INPUT)))
                            if brake_monitor is not None:
                                brake_monitor.end_synthetic_input("keyboard", sent_ok=ok_ed, vk=0x1B, key_up=False)
                                brake_monitor.begin_synthetic_input("keyboard", vk=0x1B, key_up=True)
                            ok_eu = bool(_dh()._user32.SendInput(1, ctypes.byref(inp_esc_u), ctypes.sizeof(INPUT)))
                            if brake_monitor is not None:
                                brake_monitor.end_synthetic_input("keyboard", sent_ok=ok_eu, vk=0x1B, key_up=True)
                    elif kind == "keypress":
                        combo = [tok.strip().lower() for tok in str(step.get("key") or step.get("keys") or "").split("+") if tok.strip()]
                        vks = [VK_MAP[k] for k in combo if k in VK_MAP]
                        if not vks:
                            invalid_step_err = dict(ok=False, errorCode="unknown_key", completedStepIndex=completed,
                                                    error=f"未识别按键：{step.get('key') or step.get('keys')}")
                            break
                        if not _ensure_target_focused_for_keyboard():
                            break
                        use_ime_guard = _should_temporarily_switch_ime(vks)
                        ime_ctx = self._temporary_english_ime(hwnd) if use_ime_guard else contextlib.nullcontext()
                        with ime_ctx as ime_info:
                            if isinstance(ime_info, dict) and ime_info.get("switched"):
                                extra_result["imeSwitchedForKeys"] = True
                            try:
                                for vk in vks:
                                    if not send_key(vk):
                                        break
                                    step_mutated = True
                                    held_vks.append(vk)
                                abort_ev.wait(0.015 if cooperative else 0.02)
                            finally:
                                while held_vks:
                                    send_key(held_vks.pop(), up=True)
                    elif kind == "wait_ms":
                        ms = max(0, min(5000, int(step.get("ms") or 100)))
                        abort_ev.wait(ms / 1000.0)
                    elif kind == "assert_changed":
                        # Skydive 风格微宏链局部视觉变化断言：动作未生效立即熔断后续步骤，绝不盲敲错窗口
                        timeout_ms = max(80, min(5000, int(step.get("timeout_ms") or 650)))
                        min_ratio = max(0.0001, min(0.5, float(step.get("min_ratio") or 0.0005)))
                        reg_b = step.get("region_bounds")
                        deadline_a = time.monotonic() + (timeout_ms / 1000.0)
                        changed_ok = False
                        last_ratio = 0.0
                        last_dist = 0
                        cur_png = b""
                        cur_hash = ""
                        while not abort_ev.is_set():
                            cur_png, cur_hash = _capture_assert_frame(reg_b)
                            if assert_base_png and cur_png:
                                last_dist = _OCR.frame_hash_distance(cur_hash, assert_base_hash)
                                last_ratio = _OCR.compute_pixel_change_ratio(assert_base_png, cur_png)
                                if last_dist > 1 or last_ratio >= min_ratio:
                                    changed_ok = True
                                    break
                            elif not assert_base_png:
                                changed_ok = True
                                break
                            if time.monotonic() >= deadline_a:
                                break
                            abort_ev.wait(0.06)
                        if abort_ev.is_set():
                            break
                        if changed_ok:
                            if cur_png:
                                assert_base_png, assert_base_hash = cur_png, cur_hash
                            extra_result["assertionsPassed"] = int(extra_result.get("assertionsPassed") or 0) + 1
                            extra_result["lastAssertionPixelRatio"] = round(last_ratio, 5)
                        else:
                            invalid_step_err = dict(
                                ok=False,
                                status="assertion_failed",
                                errorCode="assertion_failed",
                                screenChanged=False,
                                pixelChangeRatio=round(last_ratio, 5),
                                frameHashDistance=last_dist,
                                completedStepIndex=completed,
                                totalSteps=len(effective_steps),
                                error=(
                                    f"微宏链第 {idx + 1} 步视觉变化断言未通过（等待 {timeout_ms}ms 后像素变化率 {last_ratio:.5f} < {min_ratio}），"
                                    "已安全熔断后续动作，避免继续向未切换的目标盲操作。"
                                ),
                            )
                            break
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
                    _dh()._user32.GetCursorPos(ctypes.byref(pt))
                    send_mouse(pt.x, pt.y, held_mouse_up)
                for vk in reversed(held_vks):
                    send_key(vk, up=True)
                if brake_monitor is not None:
                    brake_status_final = brake_monitor.stop()
                    coop_rec = coop if coop is not None else getattr(self, "_coop", None)
                    if coop_rec is not None and hasattr(coop_rec, "record_brake_status"):
                        coop_rec.record_brake_status(brake_status_final)
                total_borrow_ms += int(round((time.monotonic() - borrow_t0) * 1000))
                # 零拔河原则：用户晃动或点击鼠标打断时，绝不把光标反向拽回旧坐标
                user_moved_mouse = abort_ev.is_set() and abort_reason in {"physical_mouse_move", "physical_mouse_click"}
                if has_orig_cursor and not user_moved_mouse and (not abort_ev.is_set() or cooperative):
                    try:
                        if _dh()._user32.SetCursorPos(int(orig_cursor.x), int(orig_cursor.y)):
                            cursor_restored_any = True
                    except Exception:
                        pass
                # 仅在「原本焦在用户窗口、被本次动作临时切到目标窗」时才安全归还前台焦点
                if restore_focus and fg_before and fg_before != hwnd:
                    if _COOP.restore_foreground_window(fg_before, hwnd, user32=_dh()._user32, kernel32=_kernel32):
                        focus_restored_any = True
                if coop is not None and sent_any and not abort_ev.is_set():
                    coop.mark_synthetic_input_done()
                if sent_any and hasattr(self, "invalidate_uia_cache"):
                    self.invalidate_uia_cache(int(hwnd) if hwnd else None)

            brake_meta = _make_brake_meta(brake_status_final)

            if invalid_step_err is not None:
                _clear_coop_state()
                if brake_meta:
                    invalid_step_err = dict(invalid_step_err, **brake_meta)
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
                    **brake_meta,
                    **extra_result,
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
                    **brake_meta,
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
                        **brake_meta,
                        **extra_result,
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
                **brake_meta,
                error="用户已收回键鼠，后续操作已停止。",
            )
