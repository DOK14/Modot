#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""宿主机窗口枚举、UIA 控件树遍历、单窗截图与原生 UIA 动作 Mixin。"""
from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import os
import re
import secrets
import sys
import time

from .visual_grid import normalize_screenshot_bytes
from .win32_core import *
from .win32_core import (
    _BUTTON_STYLES, _COOP, _OCR, _VISUAL_ONLY_NOTICE, _advapi32, _bstr_to_str, _choose_ocr_scale,
    _dedupe_and_prune_controls, _dwmapi, _encode_bgra_to_png, _find_chromium_render_hwnd,
    _gdi32, _guid, _has_unsaved_hint, _is_chromium_window, _is_external_browser,
    _is_rect_visible_for_hwnd, _kernel32, _native_control, _ole32, _oleaut32,
    _process_image_path, _read_back_value, _user32, _verify_rich_edit, _wake_chromium_uia,
    _window_is_cloaked, _window_state, _window_visible_frame,
)

SW_MAXIMIZE = 3
SW_MINIMIZE = 6
SW_RESTORE = 9
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
WM_CLOSE = 0x0010
UIA_WINDOW_PATTERN_ID = 10009
UIA_TRANSFORM_PATTERN_ID = 10016

if IS_WINDOWS:
    IID_WINDOW_PATTERN = _guid("0FAEF453-9208-43EF-BBB2-3B485177864F")
    IID_TRANSFORM_PATTERN = _guid("A9B55844-A55D-4EF0-926D-569C16FF89BB")
    try:
        _user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
        _user32.SetWindowPos.restype = wt.BOOL
        _user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        _user32.ShowWindow.restype = wt.BOOL
        _user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        _user32.PostMessageW.restype = wt.BOOL
        _user32.IsZoomed.argtypes = [wt.HWND]
        _user32.IsZoomed.restype = wt.BOOL
    except Exception:
        pass

def _dh():
    mod = sys.modules.get("loop.desktop_helper")
    if mod is not None:
        return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and hasattr(main_mod, "DesktopHelperEngine"):
        return main_mod
    from . import win32_core
    return win32_core


class UiaObserveMixin:
    def list_windows(self, query: str = "", include_minimized: bool = True) -> dict:
        if not IS_WINDOWS:
            return dict(ok=True, selfElevated=False, targets=[])
        fg = int(_dh()._user32.GetForegroundWindow() or 0)
        q = (query or "").strip().lower()
        found = []
        total_matching_windows = [0]

        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _cb(hwnd, _lp):
            h = int(hwnd)
            if not _dh()._user32.IsWindowVisible(h):
                return True
            if _dh()._user32.GetWindow(h, GW_OWNER):
                return True
            ex = _dh()._user32.GetWindowLongW(h, GWL_EXSTYLE)
            if ex & WS_EX_TOOLWINDOW:
                return True
            if _window_is_cloaked(h):
                return True
            title = _dh()._window_title(h)
            if not title:
                return True
            minimized = bool(_dh()._user32.IsIconic(h))
            if minimized and not include_minimized:
                return True
            total_matching_windows[0] += 1
            pid = wt.DWORD(0)
            _dh()._user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            exe = _process_image_path(int(pid.value))
            app_name = Path(exe).name if exe else _dh()._window_class(h)
            if q and (q not in title.lower()) and (q not in app_name.lower()):
                return True
            bounds = _dh()._window_rect(h)
            elev = _dh()._is_process_elevated(int(pid.value))
            cls_name = _dh()._window_class(h)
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

        _dh()._user32.EnumWindows(WNDENUMPROC(_cb), 0)
        # 标注同名歧义组，方便主模型或前端在多窗同名时做确认
        title_counts: dict[str, int] = {}
        for item in found:
            key = item["title"].strip().lower()
            title_counts[key] = title_counts.get(key, 0) + 1
        for item in found:
            key = item["title"].strip().lower()
            if title_counts[key] > 1:
                item["ambiguityGroup"] = hashlib.sha1(key.encode("utf-8")).hexdigest()[:8]
        return dict(ok=True, selfElevated=self._self_elevated, totalWindowCount=total_matching_windows[0], targets=found)

    # -------- 2. COM UIA 控件属性读取与树遍历（支持 CacheRequest 批量取属性、条件定位与短 TTL 树缓存） --------
    UIA_TREE_CACHE_TTL_SEC = 1.5

    def invalidate_uia_cache(self, hwnd: int | None = None) -> None:
        """按窗口（或全量）失效短 TTL UIA 控件树缓存（在任何变更动作或窗口状态改变后调用）。"""
        cache = getattr(self, "_uia_tree_cache", None)
        if not isinstance(cache, dict):
            return
        if hwnd is None:
            cache.clear()
        else:
            cache.pop(int(hwnd), None)

    def _get_cached_uia_tree(
        self,
        hwnd: int,
        *,
        node_limit: int,
        w_rect: list[int],
        title: str,
        boot_id: str,
    ) -> dict | None:
        cache = getattr(self, "_uia_tree_cache", None)
        if not isinstance(cache, dict):
            return None
        entry = cache.get(int(hwnd))
        if not isinstance(entry, dict):
            return None
        ttl = float(getattr(self, "_uia_tree_cache_ttl", self.UIA_TREE_CACHE_TTL_SEC))
        if ttl <= 0:
            return None
        if entry.get("bootId") != boot_id:
            cache.pop(int(hwnd), None)
            return None
        if (time.monotonic() - float(entry.get("cachedAt") or 0.0)) > ttl:
            cache.pop(int(hwnd), None)
            return None
        if entry.get("windowRect") != list(w_rect) or entry.get("title") != title:
            cache.pop(int(hwnd), None)
            return None
        if int(entry.get("nodeLimit") or 0) < int(node_limit):
            return None
        return entry

    def _store_cached_uia_tree(
        self,
        hwnd: int,
        *,
        node_limit: int,
        w_rect: list[int],
        title: str,
        boot_id: str,
        controls: list[dict],
        doc_texts: list[str],
        text_meta: dict,
        document_found: bool,
        web_content_count: int,
        raw_control_count: int,
        pruned_control_count: int,
    ) -> None:
        cache = getattr(self, "_uia_tree_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._uia_tree_cache = cache
        cache[int(hwnd)] = dict(
            bootId=boot_id,
            cachedAt=time.monotonic(),
            windowRect=list(w_rect),
            title=title,
            nodeLimit=int(node_limit),
            controls=[dict(c, bounds=list(c.get("bounds") or []), patterns=list(c.get("patterns") or []), runtimeId=list(c.get("runtimeId") or [])) for c in controls],
            docTexts=list(doc_texts),
            textMeta=dict(text_meta),
            documentFound=bool(document_found),
            webContentCount=int(web_content_count),
            rawControlCount=int(raw_control_count),
            prunedControlCount=int(pruned_control_count),
        )
        while len(cache) > 16:
            cache.pop(next(iter(cache)), None)

    def _get_or_create_cache_request(self, *, tree_scope: int = UIA_TREESCOPE_ELEMENT_AND_CHILDREN) -> int:
        """懒加载并复用指定 TreeScope 的 COM IUIAutomationCacheRequest（一次跨进程调用批量取回全部 14 项属性）。"""
        uia_ptr = int(getattr(self, "_uia_ptr", 0) or 0)
        if not IS_WINDOWS or not uia_ptr:
            return 0
        req_map = getattr(self, "_uia_cache_requests", None)
        if not isinstance(req_map, dict):
            req_map = {}
            self._uia_cache_requests = req_map
        key = (uia_ptr, int(tree_scope))
        cached = int(req_map.get(key) or 0)
        if cached:
            return cached
        cr = ctypes.c_void_p()
        hr_cr = _dh()._vtbl_call(uia_ptr, 20, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(cr))
        if hr_cr != 0 or not cr.value:
            return 0
        try:
            for prop_id in UIA_BATCH_CACHE_PROPERTY_IDS:
                hr_p = _dh()._vtbl_call(cr.value, 3, ctypes.c_long, [ctypes.c_int], int(prop_id))
                if hr_p != 0:
                    _dh()._com_release(cr)
                    return 0
            hr_ts = _dh()._vtbl_call(cr.value, 7, ctypes.c_long, [ctypes.c_int], int(tree_scope))
            if hr_ts != 0:
                _dh()._com_release(cr)
                return 0
            cvc = ctypes.c_void_p()
            hr_cvc = _dh()._vtbl_call(uia_ptr, 18, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(cvc))
            if hr_cvc == 0 and cvc.value:
                try:
                    _dh()._vtbl_call(cr.value, 9, ctypes.c_long, [ctypes.c_void_p], cvc.value)
                finally:
                    _dh()._com_release(cvc)
            req_map[key] = int(cr.value)
            return int(cr.value)
        except Exception:
            _dh()._com_release(cr)
            return 0

    def _element_runtime_id(self, el_ptr: int) -> list[int]:
        sa = ctypes.c_void_p()
        hr = _dh()._vtbl_call(el_ptr, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(sa))
        if hr != 0 or not sa.value:
            return []
        return safearray_to_int_list(sa, destroy=True)

    def _element_info_cached(self, el_ptr: int, eid: str, *, include_full_text: bool = False) -> dict | None:
        """从 COM CacheRequest 本地内存缓存零跨进程往返读取全部 14 项控件属性。"""
        ct = ctypes.c_int(0)
        hr_ct = _dh()._vtbl_call(el_ptr, 53, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ct))
        if hr_ct != 0:
            return None
        role = UIA_CONTROL_TYPES.get(ct.value, f"Type_{ct.value}")

        name_b = ctypes.c_void_p()
        _dh()._vtbl_call(el_ptr, 55, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(name_b))
        raw_name = _bstr_to_str(name_b.value)

        aid_b = ctypes.c_void_p()
        _dh()._vtbl_call(el_ptr, 61, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(aid_b))
        aid = _bstr_to_str(aid_b.value)

        enabled = wt.BOOL(1)
        _dh()._vtbl_call(el_ptr, 60, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(enabled))

        offscreen = wt.BOOL(0)
        _dh()._vtbl_call(el_ptr, 70, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(offscreen))

        rc = wt.RECT()
        _dh()._vtbl_call(el_ptr, 75, ctypes.c_long, [ctypes.POINTER(wt.RECT)], ctypes.byref(rc))
        bounds = [int(rc.left), int(rc.top), max(0, int(rc.right - rc.left)), max(0, int(rc.bottom - rc.top))]

        patterns: list[str] = []
        for pname, prop_id in UIA_BATCH_PATTERN_AVAIL_PROPS:
            v = VARIANT()
            try:
                hr_v = _dh()._vtbl_call(
                    el_ptr, 12, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(VARIANT)],
                    int(prop_id), ctypes.byref(v),
                )
                if hr_v == 0 and v.vt == VT_BOOL and int(v.boolVal) != 0:
                    patterns.append(pname)
            finally:
                try:
                    _oleaut32.VariantClear(ctypes.byref(v))
                except Exception:
                    pass

        raw_value = None
        if "Value" in patterns:
            vv = VARIANT()
            try:
                hr_vv = _dh()._vtbl_call(
                    el_ptr, 12, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(VARIANT)],
                    UIA_VALUE_VALUE_PROPERTY_ID, ctypes.byref(vv),
                )
                if hr_vv == 0 and vv.vt == VT_BSTR and vv.bstrVal:
                    raw_v = ctypes.wstring_at(vv.bstrVal)
                    if raw_v:
                        raw_value = raw_v
            finally:
                try:
                    _oleaut32.VariantClear(ctypes.byref(vv))
                except Exception:
                    pass

        if not (patterns or raw_name or aid or role in {"Custom", "DataItem", "Edit", "Document"}):
            return None

        rid: list[int] = []
        v_rid = VARIANT()
        try:
            hr_r = _dh()._vtbl_call(
                el_ptr, 12, ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(VARIANT)],
                UIA_RUNTIME_ID_PROPERTY_ID, ctypes.byref(v_rid),
            )
            if hr_r == 0 and (v_rid.vt & VT_ARRAY) and v_rid.parray:
                rid = safearray_to_int_list(v_rid.parray, destroy=False)
        finally:
            try:
                _oleaut32.VariantClear(ctypes.byref(v_rid))
            except Exception:
                pass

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
            if raw_name:
                item["_fullName"] = raw_name
            if raw_value:
                item["_fullValue"] = raw_value
        return item

    def _element_info(self, el_ptr: int, eid: str, *, include_full_text: bool = False) -> dict | None:
        ct = ctypes.c_int(0)
        _dh()._vtbl_call(el_ptr, 21, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ct))
        role = UIA_CONTROL_TYPES.get(ct.value, f"Type_{ct.value}")

        name_b = ctypes.c_void_p()
        _dh()._vtbl_call(el_ptr, 23, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(name_b))
        raw_name = _bstr_to_str(name_b.value)

        aid_b = ctypes.c_void_p()
        _dh()._vtbl_call(el_ptr, 29, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(aid_b))
        aid = _bstr_to_str(aid_b.value)

        enabled = wt.BOOL(1)
        _dh()._vtbl_call(el_ptr, 28, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(enabled))

        offscreen = wt.BOOL(0)
        _dh()._vtbl_call(el_ptr, 38, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(offscreen))

        rc = wt.RECT()
        _dh()._vtbl_call(el_ptr, 43, ctypes.c_long, [ctypes.POINTER(wt.RECT)], ctypes.byref(rc))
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
            hr_p = _dh()._vtbl_call(
                el_ptr, 14, ctypes.c_long,
                [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                pid, ctypes.byref(piid), ctypes.byref(p_ptr),
            )
            if hr_p == 0 and p_ptr.value:
                patterns.append(pname)
                if pname == "Value":
                    vb = ctypes.c_void_p()
                    if _dh()._vtbl_call(p_ptr.value, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vb)) == 0:
                        raw_v = _bstr_to_str(vb.value)
                        if raw_v:
                            raw_value = raw_v
                _dh()._com_release(p_ptr)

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

    def _walk_uia_batched(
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
    ) -> list[dict] | None:
        """基于 COM CacheRequest(TreeScope=Element|Children / Children) 的批量 UIA 遍历。

        每个父节点仅需 1 次跨进程 BuildUpdatedCache 即可一次性拉回全部子节点及全部 14 项属性，
        随后所有属性与子节点遍历均在进程内缓存完成（不可用时返回 None 自动回退逐属性 BFS）。
        """
        cr_root = self._get_or_create_cache_request(tree_scope=UIA_TREESCOPE_ELEMENT_AND_CHILDREN)
        cr_children = self._get_or_create_cache_request(tree_scope=UIA_TREESCOPE_CHILDREN)
        if not cr_root or not cr_children:
            return None

        cached_root = ctypes.c_void_p()
        hr_root = _dh()._vtbl_call(
            root_ptr, 9, ctypes.c_long,
            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            cr_root, ctypes.byref(cached_root),
        )
        if hr_root != 0 or not cached_root.value:
            return None

        out: list[dict] = []
        queue: list[tuple[int, bool, bool]] = [(int(cached_root.value), True, True)]
        visited = 0
        max_visited = max(max_nodes * visited_multiplier, 240)
        seen_texts: set[str] = set()
        _CONTAINER_ROLES = {"Pane", "Group", "Custom", "Table", "List", "DataGrid", "Header"}
        _TEXT_ROLES = {"Text", "Hyperlink", "ListItem", "DataItem", "Document", "Button", "TabItem", "TreeItem", "Edit"}
        _SINGLE_NODE_TEXT_LIMIT = 12000
        try:
            while queue and len(out) < max_nodes and visited < max_visited:
                cur_ptr, owned, children_prefetched = queue.pop(0)
                visited += 1
                descend = True
                try:
                    info = self._element_info_cached(cur_ptr, f"el_{start_index + len(out)}", include_full_text=(text_collector is not None))
                    if info is not None:
                        full_name = str(info.pop("_fullName", "") or "")
                        full_val = str(info.pop("_fullValue", "") or "")
                        if source_hwnd:
                            info["sourceHwnd"] = source_hwnd
                        if info["role"] == "Document" and stop_at_document and visited > 1:
                            if found_documents is not None:
                                _dh()._vtbl_call(cur_ptr, 1, wt.ULONG, [])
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
                    if descend and len(out) < max_nodes and visited < max_visited and len(queue) < max_visited:
                        arr_owner = 0
                        arr = ctypes.c_void_p()
                        try:
                            if children_prefetched:
                                hr_arr = _dh()._vtbl_call(cur_ptr, 19, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(arr))
                            else:
                                exp = ctypes.c_void_p()
                                hr_e = _dh()._vtbl_call(
                                    cur_ptr, 9, ctypes.c_long,
                                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                                    cr_children, ctypes.byref(exp),
                                )
                                if hr_e == 0 and exp.value:
                                    arr_owner = int(exp.value)
                                    hr_arr = _dh()._vtbl_call(arr_owner, 19, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(arr))
                                else:
                                    hr_arr = -1
                            if hr_arr == 0 and arr.value:
                                try:
                                    cnt = ctypes.c_int(0)
                                    if _dh()._vtbl_call(arr.value, 3, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(cnt)) == 0:
                                        for idx_c in range(max(0, int(cnt.value))):
                                            if len(queue) >= max_visited:
                                                break
                                            ch = ctypes.c_void_p()
                                            hr_g = _dh()._vtbl_call(
                                                arr.value, 4, ctypes.c_long,
                                                [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                                                idx_c, ctypes.byref(ch),
                                            )
                                            if hr_g == 0 and ch.value:
                                                queue.append((int(ch.value), True, False))
                                finally:
                                    _dh()._com_release(arr)
                        finally:
                            if arr_owner:
                                _dh()._com_release(arr_owner)
                finally:
                    if owned:
                        _dh()._com_release(cur_ptr)
            if queue and text_meta is not None:
                text_meta["treeBudgetTruncated"] = True
        finally:
            for ptr, owned, _ in queue:
                if owned:
                    _dh()._com_release(ptr)
        return out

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
        use_cache_request: bool = True,
    ) -> list[dict]:
        """广度优先遍历原生 COM UIA 控件树：优先走 CacheRequest 批量取属性，不支持时自动无缝回退 ControlViewWalker BFS。"""
        if not root_ptr:
            return []
        # 若调用方未在实例上显式覆盖 _element_info（如单元测试桩），优先走 CacheRequest 批量模式
        if use_cache_request and getattr(self, "_uia_ptr", 0) and "_element_info" not in getattr(self, "__dict__", {}):
            batched = self._walk_uia_batched(
                root_ptr,
                max_nodes=max_nodes,
                start_index=start_index,
                source_hwnd=source_hwnd,
                skip_empty_containers=skip_empty_containers,
                visited_multiplier=visited_multiplier,
                text_collector=text_collector,
                text_meta=text_meta,
                stop_at_document=stop_at_document,
                found_documents=found_documents,
                skip_offscreen_controls=skip_offscreen_controls,
            )
            if batched is not None:
                return batched
        if not self._walker_ptr:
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
                                _dh()._vtbl_call(cur_ptr, 1, wt.ULONG, [])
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
                        hr_c = _dh()._vtbl_call(
                            self._walker_ptr, 4, ctypes.c_long,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                            cur_ptr, ctypes.byref(child),
                        )
                        if hr_c == 0 and child.value:
                            c_ptr = child.value
                            while c_ptr and len(queue) < max_visited:
                                queue.append((c_ptr, True))
                                nxt = ctypes.c_void_p()
                                hr_n = _dh()._vtbl_call(
                                    self._walker_ptr, 6, ctypes.c_long,
                                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                                    c_ptr, ctypes.byref(nxt),
                                )
                                c_ptr = nxt.value if (hr_n == 0 and nxt.value) else 0
                finally:
                    if owned:
                        _dh()._com_release(cur_ptr)
            if queue and text_meta is not None:
                text_meta["treeBudgetTruncated"] = True
        finally:
            for ptr, owned in queue:
                if owned:
                    _dh()._com_release(ptr)
        return out

    def _find_element_by_condition(
        self,
        root_ptr: int,
        *,
        runtime_id=None,
        aid: str = "",
        name: str = "",
        role: str = "",
    ) -> tuple[bool, int]:
        """使用 IUIAutomation::CreatePropertyCondition + FindFirst(TreeScope_Subtree) 单次跨进程条件定位控件。

        返回 `(handled, found_ptr)`：`handled=False` 表示当前环境不支持条件查找，调用方应回退 BFS。
        """
        uia_ptr = int(getattr(self, "_uia_ptr", 0) or 0)
        if not IS_WINDOWS or not uia_ptr or not root_ptr:
            return False, 0

        def _make_prop_cond(prop_id: int, variant_val: VARIANT) -> int:
            c = ctypes.c_void_p()
            hr = _dh()._vtbl_call(
                uia_ptr, 23, ctypes.c_long,
                [ctypes.c_int, VARIANT, ctypes.POINTER(ctypes.c_void_p)],
                int(prop_id), variant_val, ctypes.byref(c),
            )
            return int(c.value) if (hr == 0 and c.value) else 0

        def _and_with_role(base_cond: int) -> int:
            ct_id = UIA_ROLE_TO_CONTROL_TYPE.get(str(role or "").strip())
            if not ct_id or not base_cond:
                return base_cond
            v_ct = VARIANT()
            v_ct.vt = VT_I4
            v_ct.lVal = int(ct_id)
            role_cond = _make_prop_cond(UIA_CONTROL_TYPE_PROPERTY_ID, v_ct)
            if not role_cond:
                return base_cond
            combined = ctypes.c_void_p()
            try:
                hr = _dh()._vtbl_call(
                    uia_ptr, 25, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    base_cond, role_cond, ctypes.byref(combined),
                )
                if hr == 0 and combined.value:
                    _dh()._com_release(base_cond)
                    return int(combined.value)
                return base_cond
            finally:
                _dh()._com_release(role_cond)

        def _find_first(cond_ptr: int) -> tuple[bool, int]:
            if not cond_ptr:
                return False, 0
            found = ctypes.c_void_p()
            hr = _dh()._vtbl_call(
                root_ptr, 5, ctypes.c_long,
                [ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                UIA_TREESCOPE_SUBTREE, cond_ptr, ctypes.byref(found),
            )
            if hr != 0:
                return False, 0
            return True, int(found.value or 0)

        want_rid = list(runtime_id) if isinstance(runtime_id, list) and runtime_id else None
        if want_rid is not None:
            sa = _oleaut32.SafeArrayCreateVector(VT_I4, 0, len(want_rid))
            if not sa:
                return False, 0
            for idx_r, rv in enumerate(want_rid):
                ii = wt.LONG(idx_r)
                iv = ctypes.c_int(int(rv))
                if _oleaut32.SafeArrayPutElement(sa, ctypes.byref(ii), ctypes.byref(iv)) != 0:
                    _oleaut32.SafeArrayDestroy(sa)
                    return False, 0
            v_rid = VARIANT()
            v_rid.vt = VT_ARRAY | VT_I4
            v_rid.parray = sa
            cond = 0
            try:
                cond = _make_prop_cond(UIA_RUNTIME_ID_PROPERTY_ID, v_rid)
                if not cond:
                    return False, 0
                return _find_first(cond)
            finally:
                if cond:
                    _dh()._com_release(cond)
                try:
                    _oleaut32.VariantClear(ctypes.byref(v_rid))
                except Exception:
                    pass

        handled_any = False
        if aid:
            v_aid = VARIANT()
            v_aid.vt = VT_BSTR
            v_aid.bstrVal = _oleaut32.SysAllocString(str(aid))
            cond = 0
            try:
                cond = _and_with_role(_make_prop_cond(UIA_AUTOMATION_ID_PROPERTY_ID, v_aid))
                if cond:
                    ok_q, ptr = _find_first(cond)
                    handled_any = handled_any or ok_q
                    if ptr:
                        return True, ptr
            finally:
                if cond:
                    _dh()._com_release(cond)
                try:
                    _oleaut32.VariantClear(ctypes.byref(v_aid))
                except Exception:
                    pass

        if name:
            v_name = VARIANT()
            v_name.vt = VT_BSTR
            v_name.bstrVal = _oleaut32.SysAllocString(str(name))
            cond = 0
            try:
                cond = _and_with_role(_make_prop_cond(UIA_NAME_PROPERTY_ID, v_name))
                if cond:
                    ok_q, ptr = _find_first(cond)
                    handled_any = handled_any or ok_q
                    if ptr:
                        return True, ptr
            finally:
                if cond:
                    _dh()._com_release(cond)
                try:
                    _oleaut32.VariantClear(ctypes.byref(v_name))
                except Exception:
                    pass

        return handled_any, 0

    def _find_element_by_ref(
        self,
        root_ptr: int,
        *,
        runtime_id=None,
        aid="",
        name="",
        role="",
        max_visited: int = 3200,
        use_condition: bool = True,
    ) -> int:
        """在目标窗口子树内重新定位控件（优先单次 FindFirst 条件查询，不支持时回退 BFS），返回 AddRef 后的 COM 指针。"""
        if not root_ptr:
            return 0
        if use_condition and getattr(self, "_uia_ptr", 0):
            handled, found = self._find_element_by_condition(
                root_ptr, runtime_id=runtime_id, aid=aid, name=name, role=role,
            )
            if handled:
                return found
        if not self._walker_ptr:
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
                    _dh()._vtbl_call(cur_ptr, 29, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(a_b))
                    cur_aid = _bstr_to_str(a_b.value)
                    n_b = ctypes.c_void_p()
                    _dh()._vtbl_call(cur_ptr, 23, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(n_b))
                    cur_name = _bstr_to_str(n_b.value)
                    ct = ctypes.c_int(0)
                    _dh()._vtbl_call(cur_ptr, 21, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ct))
                    cur_role = UIA_CONTROL_TYPES.get(ct.value, "")
                    if aid and cur_aid == aid and (not role or cur_role == role):
                        matched = True
                    elif name and cur_name == name and (not role or cur_role == role):
                        if not aid:
                            matched = True
                        elif not fallback:
                            _dh()._vtbl_call(cur_ptr, 1, wt.ULONG, [])  # AddRef
                            fallback = cur_ptr
                if matched:
                    if not owned:
                        _dh()._vtbl_call(cur_ptr, 1, wt.ULONG, [])  # AddRef
                    if fallback:
                        _dh()._com_release(fallback)
                    return cur_ptr
                child = ctypes.c_void_p()
                if _dh()._vtbl_call(
                    self._walker_ptr, 4, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                    cur_ptr, ctypes.byref(child),
                ) == 0 and child.value:
                    c_ptr = child.value
                    while c_ptr:
                        queue.append((c_ptr, True))
                        nxt = ctypes.c_void_p()
                        hr_n = _dh()._vtbl_call(
                            self._walker_ptr, 6, ctypes.c_long,
                            [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
                            c_ptr, ctypes.byref(nxt),
                        )
                        c_ptr = nxt.value if (hr_n == 0 and nxt.value) else 0
                if owned:
                    _dh()._com_release(cur_ptr)
        finally:
            for ptr, owned in queue:
                if owned:
                    _dh()._com_release(ptr)
        return fallback

    # -------- 3. 单窗离线截屏（绝不抓主桌面整屏） --------
    def _capture_single_window_png(
        self,
        hwnd: int,
        crop_bounds: list[int] | None = None,
        *,
        zoom_scale: float | None = None,
        include_raw_png: bool = False,
        max_long_edge: int | None = None,
        image_format: str | None = None,
    ) -> dict:
        if not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _dh()._user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法获取实时画面")
        w_rect = _dh()._window_rect(hwnd)
        w, h = w_rect[2], w_rect[3]
        if w <= 0 or h <= 0:
            return dict(ok=False, errorCode="empty_window_size", error="目标窗口尺寸为空")

        hdc_win = _dh()._user32.GetDC(0)
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_win)
        hbmp = _gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old = _gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = bool(_dh()._user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT))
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
            _dh()._user32.ReleaseDC(0, hdc_win)

        # 如传了窗口内相对裁剪区域，严格钳制在单窗边界内
        out_w, out_h = w, h
        crop_x, crop_y = 0, 0
        is_region = isinstance(crop_bounds, (list, tuple)) and len(crop_bounds) == 4
        if is_region:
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

        # 发给模型的展示图统一规范化：长边上限（默认 1568，HARNESS_DESKTOP_MAX_IMAGE_EDGE，0 禁用）+ JPEG/WebP（不可用回退 PNG）；
        # 本地 OCR 与 frameHash 始终基于原生 1:1 无损 orig_png，画质零损失。
        norm = normalize_screenshot_bytes(
            orig_png,
            window_width=w,
            window_height=h,
            orig_width=out_w,
            orig_height=out_h,
            max_long_edge=max_long_edge,
            image_format=image_format,
            zoom_scale=zoom_scale,
            is_region=is_region,
        )
        # 若 Pillow 不可用但显式要求 zoom_scale > 1，退回原有 OCR 放大器
        if (
            zoom_scale is not None
            and float(zoom_scale) > 1.05
            and norm["imageWidth"] == out_w
            and norm["imageHeight"] == out_h
            and norm["mime"] == "image/png"
        ):
            up_png, up_scale, up_w, up_h = _OCR.upscale_png(orig_png, float(zoom_scale))
            if up_w > 0 and up_h > 0 and up_w != out_w:
                norm["imageWidth"] = up_w
                norm["imageHeight"] = up_h
                norm["appliedScale"] = float(up_scale)
                norm["imageScale"] = float(up_w) / float(out_w if is_region else w)
                norm["pointsPerPixel"] = float(out_w if is_region else w) / float(up_w)
                norm["bytes"] = len(up_png)
                norm["hash"] = hashlib.sha256(up_png).hexdigest()
                norm["data_url"] = "data:image/png;base64," + base64.b64encode(up_png).decode("ascii")

        payload = dict(
            ok=True,
            width=norm["imageWidth"],
            height=norm["imageHeight"],
            imageWidth=norm["imageWidth"],
            imageHeight=norm["imageHeight"],
            windowWidth=w,
            windowHeight=h,
            origWidth=out_w,
            origHeight=out_h,
            imageScale=norm["imageScale"],
            pointsPerPixel=norm["pointsPerPixel"],
            appliedScale=round(norm["appliedScale"], 4),
            cropOrigin=[crop_x, crop_y],
            windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w, h=h),
            frameHash=frame_hash,
            bytes=norm["bytes"],
            origPngBytes=len(orig_png),
            hash=norm["hash"],
            mime=norm["mime"],
            format=norm["format"],
            ext=norm["ext"],
            data_url=norm["data_url"],
        )
        if include_raw_png:
            payload["_orig_png"] = orig_png
        return payload

    def capture_monitor_frame(self, *, hwnd: int, max_width: int = 784) -> dict:
        """面向独立置顶悬浮小窗的低开销实时单窗采样（不走 UIA、不进模型上下文）。"""
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        fg = int(_dh()._user32.GetForegroundWindow() or 0)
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
            title=_dh()._window_title(hwnd),
            version=hashlib.sha1(encoded_bytes).hexdigest()[:12],
            dataUrl=f"data:{mime};base64," + base64.b64encode(encoded_bytes).decode("ascii"),
        )

    # -------- 3b. 轻量窗口矩形探测（不遍历 UIA、不写快照缓存、不弹 HUD） --------
    def get_window_rect(self, *, hwnd: int) -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        if not hwnd or not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        fg = int(_dh()._user32.GetForegroundWindow() or 0)
        state = _window_state(hwnd, fg)
        if state == "minimized":
            return dict(
                ok=False,
                errorCode="window_minimized",
                windowState="minimized",
                targetId=f"win:{hwnd:x}",
                error="目标窗口已最小化",
            )
        w_rect = _dh()._window_rect(hwnd)
        x, y, w, h = int(w_rect[0]), int(w_rect[1]), int(w_rect[2]), int(w_rect[3])
        if w <= 0 or h <= 0:
            return dict(ok=False, errorCode="empty_window_size", error="目标窗口尺寸为空")
        bounds_dict = dict(x=x, y=y, w=w, h=h)
        return dict(
            ok=True,
            targetId=f"win:{hwnd:x}",
            windowState=state,
            rect=[x, y, w, h],
            bounds=bounds_dict,
            windowBounds=bounds_dict,
            width=w,
            height=h,
        )

    # -------- 3c. 统一窗口管理原语（move/resize/maximize/minimize/restore/close；不写快照缓存） --------
    def _uia_manage_window_fallback(
        self,
        hwnd: int,
        action: str,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> bool:
        """Win32 调用受限时的 UIA WindowPattern / TransformPattern 兜底（不写快照缓存）。"""
        if not IS_WINDOWS or not getattr(self, "_uia_ptr", 0):
            return False
        el_ptr = ctypes.c_void_p()
        hr = _dh()._vtbl_call(
            self._uia_ptr, 6, ctypes.c_long,
            [wt.HWND, ctypes.POINTER(ctypes.c_void_p)],
            hwnd, ctypes.byref(el_ptr),
        )
        if hr != 0 or not el_ptr.value:
            return False
        try:
            if action in {"maximize", "minimize", "restore", "close"}:
                pat_ptr = ctypes.c_void_p()
                hr_p = _dh()._vtbl_call(
                    el_ptr.value, 14, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                    UIA_WINDOW_PATTERN_ID, ctypes.byref(IID_WINDOW_PATTERN), ctypes.byref(pat_ptr),
                )
                if hr_p != 0 or not pat_ptr.value:
                    return False
                try:
                    if action == "close":
                        return _dh()._vtbl_call(pat_ptr.value, 3, ctypes.c_long, []) == 0
                    vis_map = {"restore": 0, "maximize": 1, "minimize": 2}
                    return _dh()._vtbl_call(pat_ptr.value, 5, ctypes.c_long, [ctypes.c_int], vis_map[action]) == 0
                finally:
                    _dh()._com_release(pat_ptr)
            if action in {"move", "resize"}:
                pat_ptr = ctypes.c_void_p()
                hr_p = _dh()._vtbl_call(
                    el_ptr.value, 14, ctypes.c_long,
                    [ctypes.c_int, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                    UIA_TRANSFORM_PATTERN_ID, ctypes.byref(IID_TRANSFORM_PATTERN), ctypes.byref(pat_ptr),
                )
                if hr_p != 0 or not pat_ptr.value:
                    return False
                try:
                    ok_all = True
                    if x is not None and y is not None:
                        ok_all = ok_all and (
                            _dh()._vtbl_call(
                                pat_ptr.value, 3, ctypes.c_long,
                                [ctypes.c_double, ctypes.c_double],
                                float(x), float(y),
                            ) == 0
                        )
                    if action == "resize" and width is not None and height is not None:
                        ok_all = ok_all and (
                            _dh()._vtbl_call(
                                pat_ptr.value, 4, ctypes.c_long,
                                [ctypes.c_double, ctypes.c_double],
                                float(width), float(height),
                            ) == 0
                        )
                    return ok_all
                finally:
                    _dh()._com_release(pat_ptr)
            return False
        except Exception:
            return False
        finally:
            _dh()._com_release(el_ptr)

    def manage_window(
        self,
        hwnd: int,
        action: str,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
    ) -> dict:
        """执行单窗管理原语：move / resize / maximize / minimize / restore / close（绝不写入快照缓存）。"""
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        act_raw = str(action or "").strip().lower()
        act_aliases = {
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
        act = act_aliases.get(act_raw, "")
        if not act:
            return dict(
                ok=False,
                errorCode="unsupported_window_action",
                action=act_raw,
                inputOccupied=False,
                error=f"不支持的窗口管理动作：{action}",
            )
        u32 = _dh()._user32
        if not hwnd or not u32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", action=act, inputOccupied=False, error="目标窗口已关闭")

        pid = wt.DWORD(0)
        try:
            u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        except Exception:
            pass
        if int(pid.value or 0) > 0:
            elevated = bool(_dh()._is_process_elevated(int(pid.value)))
            if elevated and not getattr(self, "_self_elevated", False):
                return dict(
                    ok=False,
                    errorCode="elevated_target",
                    action=act,
                    inputOccupied=False,
                    elevated=True,
                    error="目标窗口以管理员权限运行，需经用户同意并通过原生 UAC 提权助手后再执行窗口管理。",
                )

        before_rc = _dh()._window_rect(hwnd)
        title = _dh()._window_title(hwnd)
        used_uia_fallback = False
        extra: dict = {}
        ok = False
        status = act

        if act == "move":
            if x is None or y is None:
                return dict(ok=False, errorCode="invalid_params", action=act, inputOccupied=False, error="move 需要提供目标坐标 x 和 y")
            if bool(u32.IsIconic(hwnd)):
                u32.ShowWindow(hwnd, SW_RESTORE)
            ok = bool(u32.SetWindowPos(hwnd, 0, int(x), int(y), 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE))
            if not ok:
                ok = self._uia_manage_window_fallback(hwnd, "move", x=int(x), y=int(y))
                used_uia_fallback = ok
            status = "moved" if ok else "move_failed"
        elif act == "resize":
            if width is None or height is None or int(width) <= 0 or int(height) <= 0:
                return dict(ok=False, errorCode="invalid_params", action=act, inputOccupied=False, error="resize 需要提供正整数 width 和 height")
            if bool(u32.IsIconic(hwnd)):
                u32.ShowWindow(hwnd, SW_RESTORE)
            if x is not None and y is not None:
                flags = SWP_NOZORDER | SWP_NOACTIVATE
                rx, ry = int(x), int(y)
            else:
                flags = SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE
                rx, ry = 0, 0
            ok = bool(u32.SetWindowPos(hwnd, 0, rx, ry, int(width), int(height), flags))
            if not ok:
                ok = self._uia_manage_window_fallback(
                    hwnd, "resize",
                    x=(int(x) if x is not None else None),
                    y=(int(y) if y is not None else None),
                    width=int(width),
                    height=int(height),
                )
                used_uia_fallback = ok
            status = "resized" if ok else "resize_failed"
        elif act == "maximize":
            sw_ok = bool(u32.ShowWindow(hwnd, SW_MAXIMIZE))
            is_zoomed = bool(u32.IsZoomed(hwnd)) if hasattr(u32, "IsZoomed") else False
            ok = bool(sw_ok or is_zoomed)
            if not ok:
                ok = self._uia_manage_window_fallback(hwnd, "maximize")
                used_uia_fallback = ok
            status = "maximized" if ok else "maximize_failed"
        elif act == "minimize":
            sw_ok = bool(u32.ShowWindow(hwnd, SW_MINIMIZE))
            is_min = bool(u32.IsIconic(hwnd))
            ok = bool(sw_ok or is_min)
            if not ok:
                ok = self._uia_manage_window_fallback(hwnd, "minimize")
                used_uia_fallback = ok
            status = "minimized" if ok else "minimize_failed"
        elif act == "restore":
            was_min = bool(u32.IsIconic(hwnd))
            was_max = bool(u32.IsZoomed(hwnd)) if hasattr(u32, "IsZoomed") else False
            if was_min or was_max:
                u32.ShowWindow(hwnd, SW_RESTORE)
                time.sleep(0.05)
            still_min = bool(u32.IsIconic(hwnd))
            if still_min:
                if self._uia_manage_window_fallback(hwnd, "restore"):
                    used_uia_fallback = True
                    still_min = bool(u32.IsIconic(hwnd))
            ok = not still_min
            status = "restored" if ((was_min or was_max) and not still_min) else ("already_visible" if not still_min else "still_minimized")
            extra["wasMinimized"] = was_min
            if was_max:
                extra["wasMaximized"] = True
        elif act == "close":
            ok = bool(u32.PostMessageW(hwnd, WM_CLOSE, 0, 0))
            if not ok:
                ok = self._uia_manage_window_fallback(hwnd, "close")
                used_uia_fallback = ok
            if ok:
                time.sleep(0.04)
            still_open = bool(u32.IsWindow(hwnd))
            extra["closed"] = not still_open
            status = "closed" if (ok and not still_open) else ("close_requested" if ok else "close_failed")

        still_exists = bool(u32.IsWindow(hwnd))
        after_rc = _dh()._window_rect(hwnd) if still_exists else before_rc
        fg_now = int(u32.GetForegroundWindow() or 0) if still_exists else 0
        if not still_exists:
            win_state = "closed"
        elif bool(u32.IsIconic(hwnd)):
            win_state = "minimized"
        elif hasattr(u32, "IsZoomed") and bool(u32.IsZoomed(hwnd)):
            win_state = "maximized"
        else:
            win_state = "visible" if int(hwnd) == fg_now else "visible_background"

        rect_dict = dict(x=int(after_rc[0]), y=int(after_rc[1]), width=int(after_rc[2]), height=int(after_rc[3]))
        bounds_dict = dict(x=int(after_rc[0]), y=int(after_rc[1]), w=int(after_rc[2]), h=int(after_rc[3]))
        res = dict(
            ok=bool(ok),
            status=status,
            action=act,
            targetId=f"win:{hwnd:x}",
            rect=rect_dict,
            bounds=bounds_dict,
            windowBounds=bounds_dict,
            windowState=win_state,
            title=title,
            inputOccupied=False,
            **extra,
        )
        if used_uia_fallback:
            res["fallback"] = "uia"
        if ok:
            self.invalidate_uia_cache(hwnd)
        if not ok:
            res["errorCode"] = status
            res["error"] = f"窗口管理动作 {act} 执行失败"
        return res

    # -------- 4. 观测窗口 --------
    def observe_window(self, *, hwnd: int, capture: str = "none", crop_bounds=None,
                       element_id: str | None = None, max_nodes: int = 160,
                       text_offset: int = 0, max_text_chars: int = 6000,
                       ocr: str = "auto", zoom_scale: float | None = None,
                       max_long_edge: int | None = None, image_format: str | None = None,
                       fresh: bool = False, compact: bool = False) -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="桌面助手仅支持 Windows")
        t0 = time.monotonic()
        if not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        fg = int(_dh()._user32.GetForegroundWindow() or 0)
        state = _window_state(hwnd, fg)
        pid = wt.DWORD(0)
        _dh()._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        elevated = bool(_dh()._is_process_elevated(int(pid.value)))
        title = _dh()._window_title(hwnd)
        w_rect = _dh()._window_rect(hwnd)
        cls_name = _dh()._window_class(hwnd)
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

        boot_id = getattr(self, "_snap_boot_id", None)
        if not boot_id:
            boot_id = secrets.token_hex(4)
            self._snap_boot_id = boot_id

        controls: list[dict] = []
        doc_texts: list[str] = []
        text_meta: dict = dict(treeBudgetTruncated=False, singleNodeTruncated=False, offscreenTextSkipped=False)
        document_found = False
        web_content_count = 0
        raw_control_count = 0
        pruned_control_count = 0
        uia_cache_hit = False
        node_limit = max(10, min(int(max_nodes), 400))

        cached_tree = None
        if self._uia_ptr and not fresh:
            cached_tree = self._get_cached_uia_tree(
                hwnd,
                node_limit=node_limit,
                w_rect=w_rect,
                title=title,
                boot_id=boot_id,
            )

        if cached_tree is not None:
            uia_cache_hit = True
            controls = [
                dict(c, bounds=list(c.get("bounds") or []), patterns=list(c.get("patterns") or []), runtimeId=list(c.get("runtimeId") or []))
                for c in (cached_tree.get("controls") or [])[:node_limit]
            ]
            for idx_c, c_item in enumerate(controls):
                c_item["elementId"] = f"el_{idx_c}"
            doc_texts = list(cached_tree.get("docTexts") or [])
            text_meta = dict(cached_tree.get("textMeta") or text_meta)
            document_found = bool(cached_tree.get("documentFound"))
            web_content_count = min(int(cached_tree.get("webContentCount") or 0), len(controls))
            raw_control_count = int(cached_tree.get("rawControlCount") or len(controls))
            pruned_control_count = int(cached_tree.get("prunedControlCount") or 0)
        elif self._uia_ptr:
            render_hwnd = _find_chromium_render_hwnd(hwnd) if is_chromium else 0
            if is_chromium:
                _wake_chromium_uia(hwnd, render_hwnd)

            doc_controls: list[dict] = []
            # 1. 对 Chromium/Edge 优先直挂 Chrome_RenderWidgetHostHWND 网页文档子树（不被外层工具栏控件挤占）
            if render_hwnd:
                doc_budget = max(node_limit - 36, node_limit // 2)
                for attempt in range(2):
                    doc_ptr = ctypes.c_void_p()
                    hr_d = _dh()._vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], render_hwnd, ctypes.byref(doc_ptr))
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
                            _dh()._com_release(doc_ptr)
                    if len(doc_controls) > 1:
                        document_found = True
                        break
                    if attempt == 0:
                        time.sleep(0.18)

            # 2. 遍历顶层窗口（外部浏览器若未拿到 Document 子树，绝不把外层浏览器工具栏文字误标为网页正文）
            el_ptr = ctypes.c_void_p()
            hr = _dh()._vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], hwnd, ctypes.byref(el_ptr))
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
                        _dh()._com_release(d_ptr)
                    _dh()._com_release(el_ptr)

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
            self._store_cached_uia_tree(
                hwnd,
                node_limit=node_limit,
                w_rect=w_rect,
                title=title,
                boot_id=boot_id,
                controls=controls,
                doc_texts=doc_texts,
                text_meta=text_meta,
                document_found=document_found,
                web_content_count=web_content_count,
                raw_control_count=raw_control_count,
                pruned_control_count=pruned_control_count,
            )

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

        self._snap_seq = int(getattr(self, "_snap_seq", 0)) + 1
        snap_ver = f"sv_{boot_id}_{int(hwnd)}_{self._snap_seq}"

        image = None
        capture_error = None
        capture_scale_meta: dict = {}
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
            cap_kw: dict = dict(
                zoom_scale=zoom_scale if want_image else 1.0,
                include_raw_png=True,
            )
            if max_long_edge is not None:
                cap_kw["max_long_edge"] = max_long_edge
            if image_format is not None:
                cap_kw["image_format"] = image_format
            cap = self._capture_single_window_png(
                hwnd,
                crop if capture == "region" else None,
                **cap_kw,
            )
            if cap.get("ok") and want_image:
                img_w = int(cap.get("imageWidth") or cap.get("width") or 0)
                img_h = int(cap.get("imageHeight") or cap.get("height") or 0)
                win_w_c = int(cap.get("windowWidth") or w_rect[2] or 0)
                win_h_c = int(cap.get("windowHeight") or w_rect[3] or 0)
                orig_w_c = int(cap.get("origWidth") or win_w_c or img_w or 0)
                img_mime = str(cap.get("mime") or "image/png")
                img_fmt = str(cap.get("format") or "PNG")
                img_ext = str(cap.get("ext") or {"JPEG": "jpg", "WEBP": "webp", "PNG": "png"}.get(img_fmt.upper(), "png"))
                scale_ref = orig_w_c if (capture == "region" and orig_w_c > 0) else (win_w_c or img_w or 1)
                img_scale = float(cap["imageScale"]) if cap.get("imageScale") is not None else (float(img_w) / float(scale_ref) if img_w > 0 else 1.0)
                pts_per_px = float(cap["pointsPerPixel"]) if cap.get("pointsPerPixel") is not None else (float(scale_ref) / float(img_w) if img_w > 0 else 1.0)
                capture_scale_meta = dict(
                    imageWidth=img_w,
                    imageHeight=img_h,
                    imageScale=img_scale,
                    pointsPerPixel=pts_per_px,
                    mime=img_mime,
                    format=img_fmt,
                )
                image = dict(
                    name=f"{title[:40] or 'window'}_{snap_ver}.{img_ext}",
                    bytes=cap["bytes"],
                    hash=cap["hash"],
                    mime=img_mime,
                    format=img_fmt,
                    width=img_w,
                    height=img_h,
                    imageWidth=img_w,
                    imageHeight=img_h,
                    windowWidth=win_w_c,
                    windowHeight=win_h_c,
                    imageScale=img_scale,
                    pointsPerPixel=pts_per_px,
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
            hwnd=int(hwnd),
            controls={c["elementId"]: c for c in controls},
            windowBounds=list(w_rect),
            windowSize=[w_rect[2], w_rect[3]],
            frameHash=(cap.get("frameHash") if isinstance(cap, dict) and cap.get("ok") else ""),
            ocrLines=ocr_lines,
            capturedAt=time.monotonic(),
        )
        while len(self._snapshots) > 24:
            self._snapshots.pop(next(iter(self._snapshots)), None)

        def _export_control(ctrl: dict) -> dict:
            out_c = {k: v for k, v in ctrl.items() if k not in {"runtimeId", "sourceHwnd"}}
            b = out_c.get("bounds")
            if isinstance(b, list) and len(b) == 4:
                out_c["relBounds"] = [int(b[0]) - w_rect[0], int(b[1]) - w_rect[1], int(b[2]), int(b[3])]
            return out_c

        result = dict(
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
            windowWidth=int(w_rect[2]),
            windowHeight=int(w_rect[3]),
            **capture_scale_meta,
            coordinateSystem="controls[].bounds=screen_abs; controls[].relBounds/ocrLines[].bounds/unexpandedItems[].bounds/crop_bounds/region_bounds=window_relative",
            elapsedMs=int((time.monotonic() - t0) * 1000),
            **({"uiaCacheHit": True} if uia_cache_hit else {}),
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
        if compact:
            return compact_observe_payload(result, compact_controls=True, compact_ocr=True)
        return result

    def _read_control_state(self, el_ptr: int, *, action: str = "", pat_ptr: int = 0) -> dict:
        """读取目标 UIA 控件的动作前后状态快照（toggleState/expandCollapseState/isSelected/value/name/enabled）。"""
        state: dict = {}
        if not el_ptr:
            return state
        try:
            name_b = ctypes.c_void_p()
            if _dh()._vtbl_call(el_ptr, 23, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(name_b)) == 0:
                state["name"] = _bstr_to_str(name_b.value)[:200]
        except Exception:
            pass
        try:
            en = wt.BOOL(1)
            if _dh()._vtbl_call(el_ptr, 28, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(en)) == 0:
                state["enabled"] = bool(en.value)
        except Exception:
            pass
        act_l = str(action or "").strip().lower()
        if pat_ptr:
            try:
                if act_l == "toggle":
                    ts = ctypes.c_int(-1)
                    if _dh()._vtbl_call(pat_ptr, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ts)) == 0:
                        state["toggleState"] = UIA_TOGGLE_STATES.get(int(ts.value), str(int(ts.value)))
                elif act_l in {"expand", "collapse"}:
                    ecs = ctypes.c_int(-1)
                    if _dh()._vtbl_call(pat_ptr, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_int)], ctypes.byref(ecs)) == 0:
                        state["expandCollapseState"] = UIA_EXPAND_COLLAPSE_STATES.get(int(ecs.value), str(int(ecs.value)))
                elif act_l == "select":
                    sel = wt.BOOL(0)
                    if _dh()._vtbl_call(pat_ptr, 6, ctypes.c_long, [ctypes.POINTER(wt.BOOL)], ctypes.byref(sel)) == 0:
                        state["isSelected"] = bool(sel.value)
                elif act_l == "set_value":
                    vb = ctypes.c_void_p()
                    if _dh()._vtbl_call(pat_ptr, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(vb)) == 0:
                        state["value"] = _bstr_to_str(vb.value)[:240]
            except Exception:
                pass
        return state

    # -------- 5. 非侵入原生 COM UIA 语义操作（绝不静默降级 SendInput） --------
    def act_uia(self, *, hwnd: int, action: str, snapshot_version: str = "",
                element_id: str = "", aid: str = "", name: str = "", value: str = "") -> dict:
        if not IS_WINDOWS:
            return dict(ok=False, errorCode="unsupported_os", error="仅支持 Windows")
        if not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _dh()._user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化")

        pid = wt.DWORD(0)
        _dh()._user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        elevated = bool(_dh()._is_process_elevated(int(pid.value)))
        if elevated and not self._self_elevated:
            return dict(
                ok=False,
                errorCode="elevated_target",
                inputOccupied=False,
                elevated=True,
                error="目标窗口以管理员权限运行，当前普通权限助手受 Windows UIPI 隔离限制；经用户同意后可通过原生 UAC 拉起临时高权限助手。",
            )

        def _stale_err(msg: str) -> dict:
            return dict(
                ok=False,
                errorCode="stale_snapshot",
                reason="stale_snapshot",
                staleSnapshot=True,
                inputOccupied=False,
                error=msg,
            )

        snaps = getattr(self, "_snapshots", None) or {}
        snap_ver_clean = str(snapshot_version or "").strip()
        el_id_clean = str(element_id or "").strip()
        snap_el = None

        if el_id_clean:
            if not snap_ver_clean:
                return _stale_err("缺少 snapshot_version，拒绝按旧 element_id 回落到最新快照；请先重新调用 desktop_observe。")
            snap = snaps.get(snap_ver_clean)
            if not isinstance(snap, dict):
                return _stale_err(f"快照版本 {snap_ver_clean} 已失效或已从缓存淘汰（或助手已重启），请先重新调用 desktop_observe。")
            if int(snap.get("hwnd") or 0) != int(hwnd):
                return _stale_err(f"快照版本 {snap_ver_clean} 与当前目标窗口不匹配，请先重新调用 desktop_observe。")
            snap_el = (snap.get("controls") or {}).get(el_id_clean)
            if not isinstance(snap_el, dict):
                return _stale_err(f"控件 {el_id_clean} 不属于快照 {snap_ver_clean}，请先重新调用 desktop_observe。")
        elif snap_ver_clean:
            snap = snaps.get(snap_ver_clean)
            if not isinstance(snap, dict):
                return _stale_err(f"快照版本 {snap_ver_clean} 已失效或已从缓存淘汰（或助手已重启），请先重新调用 desktop_observe。")
            if int(snap.get("hwnd") or 0) != int(hwnd):
                return _stale_err(f"快照版本 {snap_ver_clean} 与当前目标窗口不匹配，请先重新调用 desktop_observe。")

        self._show_background_hud(hwnd, "后台操作中", ttl_sec=6.0)

        search_hwnds: list[int] = []
        snap_src = int((snap_el or {}).get("sourceHwnd") or 0)
        if snap_src and _dh()._user32.IsWindow(snap_src):
            search_hwnds.append(snap_src)
        if hwnd not in search_hwnds:
            search_hwnds.append(hwnd)

        root_ptr = ctypes.c_void_p()
        target_ptr = 0
        for candidate_hwnd in search_hwnds:
            cand_root = ctypes.c_void_p()
            hr = _dh()._vtbl_call(self._uia_ptr, 6, ctypes.c_long, [wt.HWND, ctypes.POINTER(ctypes.c_void_p)], candidate_hwnd, ctypes.byref(cand_root))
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
            _dh()._com_release(cand_root)

        if not target_ptr:
            if (action or "").strip().lower() == "scroll":
                return self._scroll_background_wheel_verified(
                    hwnd,
                    direction=str(value or "down"),
                    region_bounds=None,
                )
            return dict(ok=False, errorCode="element_not_found", inputOccupied=False, error="未在当前窗口找到目标控件，请先重新观测")

        w_rect = _dh()._window_rect(hwnd)
        el_rc = wt.RECT()
        _dh()._vtbl_call(target_ptr, 43, ctypes.c_long, [ctypes.POINTER(wt.RECT)], ctypes.byref(el_rc))
        el_bounds = [int(el_rc.left), int(el_rc.top), max(0, int(el_rc.right - el_rc.left)), max(0, int(el_rc.bottom - el_rc.top))]

        try:

            fg_before = int(_dh()._user32.GetForegroundWindow() or 0)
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
            hr_p = _dh()._vtbl_call(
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
            chromium = False
            rich_edit = False
            state_before = self._read_control_state(target_ptr, action=action_l, pat_ptr=pat_ptr.value)
            state_after: dict = {}
            try:
                if action_l == "set_value":
                    control, control_class = _native_control(hwnd, target_ptr, vtbl_call=_dh()._vtbl_call)
                    edit = control if control_class == "edit" else 0
                    rich_edit = control_class in {"richedit50w", "richedit20w"}
                    # WM_SETTEXT 能改只读框，直填前保留原来由 ValuePattern 执行的可写性检查。
                    if edit and (not _dh()._user32.IsWindowEnabled(edit) or _dh()._user32.GetWindowLongW(edit, GWL_STYLE) & ES_READONLY):
                        return dict(ok=False, errorCode="control_not_actionable", inputOccupied=False,
                                    detail="输入框已禁用或只读，未填写。")
                    expected = str(value or "")
                    bstr = _oleaut32.SysAllocString(expected)
                    try:
                        if edit:
                            # 标准 Edit 的 UIA SetValue 会激活目标窗。只给输入框发文字，仍用 UIA 读回核对。
                            if not _dh()._user32.SendMessageW(edit, WM_SETTEXT, 0, bstr):
                                return dict(ok=False, errorCode="uia_action_failed", inputOccupied=False,
                                            error="Windows 输入框未接受填写。")
                            hr_act = 0
                        else:
                            hr_act = _dh()._vtbl_call(pat_ptr.value, slot, ctypes.c_long, [ctypes.c_void_p], bstr)
                    finally:
                        _oleaut32.SysFreeString(bstr)
                    if hr_act == 0:
                        chromium = not edit and _is_chromium_window(_dh()._window_class(hwnd), "")
                        verified_value = _read_back_value(pat_ptr.value, expected, chromium=chromium, vtbl_call=_dh()._vtbl_call)
                        if rich_edit and verified_value is not None:
                            verified_value, value_matched = _verify_rich_edit(control, verified_value, expected)
                        elif verified_value is not None or chromium:
                            value_matched = verified_value == expected
                elif action_l in _BUTTON_STYLES:
                    button, control_class = _native_control(hwnd, target_ptr, vtbl_call=_dh()._vtbl_call)
                    if control_class == "button" and (_dh()._user32.GetWindowLongW(button, GWL_STYLE) & BS_TYPEMASK) in _BUTTON_STYLES[action_l]:
                        if not _dh()._user32.IsWindowEnabled(button):
                            return dict(ok=False, errorCode="control_not_actionable", inputOccupied=False,
                                        detail="按钮已禁用，未点击。")
                        # BM_CLICK 和键盘按下都会抢焦点。只给该按钮设置按下态并通知释放，
                        # 让控件自己处理点击、三态切换和单选互斥。没有按键进入系统输入队列。
                        _dh()._user32.SendMessageW(button, BM_SETSTATE, 1, 0)
                        # 空格的扫描码 0x39，已按下、释放、重复次数 1。
                        _dh()._user32.SendMessageW(button, WM_KEYUP, VK_SPACE, 0xC0390001)
                        hr_act = 0
                    else:
                        hr_act = _dh()._vtbl_call(pat_ptr.value, slot, ctypes.c_long, [])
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
                    hr_act = _dh()._vtbl_call(pat_ptr.value, slot, ctypes.c_long, [ctypes.c_int, ctypes.c_int], h_amt, v_amt)
                else:
                    hr_act = _dh()._vtbl_call(pat_ptr.value, slot, ctypes.c_long, [])

                if hr_act == 0:
                    self.invalidate_uia_cache(hwnd)
                    if not _dh()._user32.IsWindow(hwnd):
                        state_after = {"windowExists": False}
                    elif action_l == "set_value":
                        state_after = self._read_control_state(target_ptr, action="", pat_ptr=0)
                        if verified_value is not None:
                            state_after["value"] = str(verified_value)[:240]
                    else:
                        state_after = self._read_control_state(target_ptr, action=action_l, pat_ptr=pat_ptr.value)
                        # Chromium 辅助功能树异步刷新时补一次极短复读，避免误报未生效
                        if action_l in {"toggle", "expand", "collapse", "select"} and state_after == state_before:
                            if _is_chromium_window(_dh()._window_class(hwnd), ""):
                                time.sleep(0.03)
                                if _dh()._user32.IsWindow(hwnd):
                                    state_after = self._read_control_state(target_ptr, action=action_l, pat_ptr=pat_ptr.value)
                                else:
                                    state_after = {"windowExists": False}
            finally:
                _dh()._com_release(pat_ptr)

            fg_after = int(_dh()._user32.GetForegroundWindow() or 0)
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

            state_changed = bool(state_before != state_after)
            effect_verified = True
            unverified_reason = ""
            if action_l == "toggle":
                if "toggleState" in state_before and "toggleState" in state_after:
                    if state_after["toggleState"] == state_before["toggleState"]:
                        effect_verified = False
                        unverified_reason = f"toggle_state_unchanged:{state_after['toggleState']}"
            elif action_l == "expand":
                if "expandCollapseState" in state_after:
                    if state_after["expandCollapseState"] not in {"expanded", "partially_expanded"}:
                        effect_verified = False
                        unverified_reason = f"expand_not_applied:{state_after['expandCollapseState']}"
            elif action_l == "collapse":
                if "expandCollapseState" in state_after:
                    if state_after["expandCollapseState"] != "collapsed":
                        effect_verified = False
                        unverified_reason = f"collapse_not_applied:{state_after['expandCollapseState']}"
            elif action_l == "select":
                if "isSelected" in state_after:
                    if not bool(state_after["isSelected"]):
                        effect_verified = False
                        unverified_reason = "selection_not_applied"
            elif action_l == "set_value":
                if value_matched is False:
                    effect_verified = False
                    unverified_reason = "value_mismatch"

            res = dict(
                ok=True,
                status="control_acted",
                action=action_l,
                inputOccupied=False,
                focusStolenByApp=focus_stolen,
                elementBounds=el_bounds,
                windowBounds=dict(x=w_rect[0], y=w_rect[1], w=w_rect[2], h=w_rect[3]),
                stateBefore=state_before,
                stateAfter=state_after,
                stateChanged=state_changed,
                effectVerified=effect_verified,
            )
            if action_l == "set_value" and (chromium or rich_edit) and value_matched is False:
                res.update(
                    ok=False,
                    status="value_unconfirmed",
                    errorCode="value_unconfirmed",
                    valueMatched=False,
                    effectVerified=False,
                    unverifiedReason="value_mismatch",
                    error="已执行一次填写，但未核对到目标文字。请先查看输入框当前内容。",
                )
            elif not effect_verified:
                res.update(
                    ok=False,
                    status="effect_unverified",
                    errorCode="effect_unverified",
                    effectVerified=False,
                    unverifiedReason=unverified_reason,
                    error=f"UIA {action_l} 已执行，但目标控件状态未按预期生效（{unverified_reason}）。",
                )
                if action_l == "set_value":
                    res["valueMatched"] = False
            if verified_value is not None:
                res["verifiedValue"] = verified_value
                res["valueMatched"] = value_matched
            return res
        finally:
            if target_ptr:
                _dh()._com_release(target_ptr)
            _dh()._com_release(root_ptr)
