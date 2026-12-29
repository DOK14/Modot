#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自绘界面文字定位点击（act_click_text）与多页后台滚动阅读（act_scroll_read）Mixin。"""
from __future__ import annotations

import ctypes
import re
import sys
import time

from .win32_core import *
from .win32_core import (
    _COOP, _OCR, _VISUAL_ONLY_NOTICE, _choose_ocr_scale,
    _is_chromium_window, _kernel32, _window_state,
)

def _dh():
    mod = sys.modules.get("loop.desktop_helper")
    if mod is not None:
        return mod
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and hasattr(main_mod, "DesktopHelperEngine"):
        return main_mod
    from . import win32_core
    return win32_core


class OcrActionsMixin:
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

    @staticmethod
    def _ocr_resilience_meta(ocr_res: dict | None) -> dict:
        if not isinstance(ocr_res, dict):
            return {}
        meta: dict = {}
        if ocr_res.get("ocrDegraded") or ocr_res.get("uiaTextFallback"):
            meta["ocrDegraded"] = True
        if ocr_res.get("ocrPolicyBlocked"):
            meta["ocrPolicyBlocked"] = True
        if ocr_res.get("ocrFallbackChannel"):
            meta["ocrFallbackChannel"] = str(ocr_res["ocrFallbackChannel"])
        if ocr_res.get("ocrNotice"):
            meta["ocrNotice"] = str(ocr_res["ocrNotice"])
        if ocr_res.get("uiaTextFallback"):
            meta["uiaTextFallback"] = True
            meta["textLocateSource"] = "uia_text_fallback"
        engines = ocr_res.get("ocrEnginesUsed")
        if isinstance(engines, list) and engines:
            meta["ocrEnginesUsed"] = list(engines)
        return meta

    def _collect_uia_fallback_lines(self, hwnd: int, *, snapshot_version: str = "") -> list[dict]:
        """当本地 OCR 因策略拦截或不可用降级时，从实时 UIA 树或最新快照提取可见控件文字与窗口相对边界框。"""
        w_rect = _dh()._window_rect(hwnd)
        wx, wy, ww, wh = int(w_rect[0]), int(w_rect[1]), int(w_rect[2]), int(w_rect[3])
        controls: list[dict] = []

        obs_fn = getattr(self, "observe_window", None)
        if callable(obs_fn):
            snaps = getattr(self, "_snapshots", None)
            prev_keys = set(snaps.keys()) if isinstance(snaps, dict) else set()
            prev_seq = getattr(self, "_snap_seq", 0)
            obs = None
            try:
                obs = obs_fn(hwnd=hwnd, capture="none", ocr="off", max_nodes=240, compact=False)
            except TypeError:
                try:
                    obs = obs_fn(hwnd=hwnd, capture="none", ocr="off")
                except Exception:
                    obs = None
            except Exception:
                obs = None
            finally:
                if isinstance(snaps, dict):
                    for k in list(snaps.keys()):
                        if k not in prev_keys:
                            snaps.pop(k, None)
                    if hasattr(self, "_snap_seq"):
                        self._snap_seq = prev_seq
            if isinstance(obs, dict) and obs.get("ok") and isinstance(obs.get("controls"), list):
                controls = [c for c in obs["controls"] if isinstance(c, dict)]

        if not controls:
            snaps = getattr(self, "_snapshots", None)
            if isinstance(snaps, dict):
                snap = snaps.get(snapshot_version) if (snapshot_version and snapshot_version in snaps) else None
                if snap is not None and snap.get("hwnd") != int(hwnd):
                    snap = None
                if snap is None:
                    for item in reversed(list(snaps.values())):
                        if isinstance(item, dict) and item.get("hwnd") == int(hwnd) and item.get("controls"):
                            snap = item
                            break
                if isinstance(snap, dict) and isinstance(snap.get("controls"), dict):
                    controls = [c for c in snap["controls"].values() if isinstance(c, dict)]

        skip_roles = {"Window", "Document", "ScrollBar", "TitleBar", "MenuBar", "StatusBar"}
        lines_out: list[dict] = []
        for idx, ctrl in enumerate(controls):
            if ctrl.get("offscreen"):
                continue
            role = str(ctrl.get("role") or "")
            if role in skip_roles:
                continue
            rb = ctrl.get("relBounds")
            if isinstance(rb, (list, tuple)) and len(rb) == 4:
                rx, ry, rw, rh = [int(v) for v in rb]
            else:
                cb = ctrl.get("bounds")
                if not isinstance(cb, (list, tuple)) or len(cb) != 4:
                    continue
                rx, ry, rw, rh = int(cb[0]) - wx, int(cb[1]) - wy, int(cb[2]), int(cb[3])
            if rw <= 0 or rh <= 0:
                continue
            if ww > 0 and wh > 0:
                if rx + rw <= 0 or ry + rh <= 0 or rx >= ww or ry >= wh:
                    continue
                rx_c = max(0, rx)
                ry_c = max(0, ry)
                rw_c = min(ww - rx_c, rx + rw - rx_c)
                rh_c = min(wh - ry_c, ry + rh - ry_c)
                if rw_c <= 0 or rh_c <= 0:
                    continue
                rx, ry, rw, rh = rx_c, ry_c, rw_c, rh_c
            seen_keys: set[str] = set()
            eid = str(ctrl.get("elementId") or f"u{idx}")
            for f_idx, raw_t in enumerate((ctrl.get("name"), ctrl.get("label"), ctrl.get("value"))):
                cleaned = _OCR.clean_display_text(str(raw_t or ""))
                if not cleaned:
                    continue
                nk = _OCR.normalize_match_key(cleaned)
                if not nk or nk in seen_keys:
                    continue
                seen_keys.add(nk)
                lines_out.append({
                    "id": f"uia_{eid}_{f_idx}",
                    "text": cleaned,
                    "bounds": [rx, ry, rw, rh],
                    "center": [rx + rw // 2, ry + rh // 2],
                    "words": [{"text": cleaned, "bounds": [rx, ry, rw, rh]}],
                    "source": "uia_text_fallback",
                    "elementId": eid,
                    "role": role,
                })
        lines_out.sort(key=lambda ln: (ln["bounds"][1] // 8, ln["bounds"][0]))
        return lines_out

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
        input_method: str = "auto",
        verify_before_enter: bool = False,
        menu_item: str = "",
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
        if not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _dh()._user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法按画面文字点击")

        resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
        if resized_err is not None:
            return resized_err

        coop = self._get_coop() if cooperative else None
        text_to_type = str(type_text or "")
        menu_item_text = str(menu_item or "").strip()
        is_right_click_action = str(action or "").strip().lower() == "right_click_text"
        has_text_input = bool(text_to_type or press_enter or select_all)
        needs_menu_hold = bool(is_right_click_action and menu_item_text)
        target_title = _dh()._window_title(hwnd) if cooperative else ""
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
                if ocr_i.get("ocrTimeout") or ocr_i.get("ocrCancelled"):
                    return dict(
                        ok=False,
                        errorCode=str(ocr_i.get("errorCode") or ("cancelled" if ocr_i.get("ocrCancelled") else "ocr_read_timeout")),
                        inputOccupied=False,
                        **({"ocrTimeout": True} if ocr_i.get("ocrTimeout") else {}),
                        **({"ocrRestarted": True} if ocr_i.get("ocrRestarted") else {}),
                        **({"ocrRestartCount": int(ocr_i["ocrRestartCount"])} if ocr_i.get("ocrRestartCount") is not None else {}),
                        error=str(ocr_i.get("error") or "本地 OCR 读取超时，已仅重启 OCR 进程。"),
                    ), None, cap_i, orig_i, ocr_i
                degraded_notice = str(
                    ocr_i.get("ocrNotice")
                    or (
                        getattr(_OCR, "OCR_POLICY_DEGRADED_NOTICE", "系统策略限制了 PowerShell OCR，已自动降级为 UIA 控件文字识别模式。")
                        if ocr_i.get("ocrPolicyBlocked")
                        else "本地 OCR 不可用，已自动降级为 UIA 控件文字识别模式。"
                    )
                )
                uia_lines = self._collect_uia_fallback_lines(hwnd, snapshot_version=snapshot_version)
                ocr_eff = dict(
                    ok=bool(uia_lines),
                    elapsedMs=0,
                    lines=uia_lines,
                    ocrDegraded=True,
                    ocrPolicyBlocked=bool(ocr_i.get("ocrPolicyBlocked")),
                    ocrFallbackChannel=str(ocr_i.get("ocrFallbackChannel") or "uia_only"),
                    ocrNotice=degraded_notice,
                    uiaTextFallback=True,
                )
                if not uia_lines:
                    return dict(
                        ok=False,
                        errorCode=("ocr_policy_blocked" if ocr_i.get("ocrPolicyBlocked") else "ocr_unavailable"),
                        inputOccupied=False,
                        uiaFallbackAttempted=True,
                        **self._ocr_resilience_meta(ocr_eff),
                        error=f"本地 OCR 不可用：{ocr_i.get('error')}",
                    ), None, cap_i, orig_i, ocr_eff
                ocr_i = ocr_eff
            res_meta_i = self._ocr_resilience_meta(ocr_i)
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
                    **res_meta_i,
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
                            **res_meta_i,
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
                        **res_meta_i,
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
            w_pre = _dh()._window_rect(hwnd)
            # 先探测当前落点是否已直接暴露（若仅被自家监看小窗挡住会自动让位；若未允许自动切前台且仍被遮挡则直接 0 碰鼠标拒点）
            pre_occ = self._check_point_occlusion(hwnd, w_pre[0] + cx, w_pre[1] + cy) if check_occlusion else None
            if pre_occ is not None and not (cooperative and auto_foreground):
                self._emit_coop_status(hwnd, status_path, "cleared", "")
                return pre_occ

            cur_fg_pre = int(_dh()._user32.GetForegroundWindow() or 0) if (has_text_input or needs_menu_hold) else 0
            need_fg_now = bool(
                cooperative
                and auto_foreground
                and (pre_occ is not None or ((has_text_input or needs_menu_hold) and cur_fg_pre != int(hwnd)))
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
                if not _dh()._user32.IsWindow(hwnd):
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
                if _dh()._user32.IsIconic(hwnd):
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法按画面文字点击")
                resized_err = self._check_snapshot_size_guard(hwnd, snapshot_version)
                if resized_err is not None:
                    self._emit_coop_status(hwnd, status_path, "cleared", "")
                    return resized_err

            attempt += 1
            fg_orig = int(_dh()._user32.GetForegroundWindow() or 0) if (restore_focus or cooperative or auto_foreground) else 0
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
                    if _COOP.restore_foreground_window(fg_orig, hwnd, user32=_dh()._user32, kernel32=_kernel32):
                        focus_restored = True
                return focus_restored

            if need_fg_now and fg_orig != int(hwnd):
                brought_fg = bool(_COOP.activate_window_briefly(hwnd, user32=_dh()._user32, kernel32=_kernel32))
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
            w_pre = _dh()._window_rect(hwnd)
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
            if needs_menu_hold:
                before_pops = _dh()._visible_same_pid_popups(hwnd)
                click_steps.append({"action": "click_menu_item", "text": menu_item_text, "before_popups": before_pops})
            if has_text_input:
                click_steps.append({"action": "wait_ms", "ms": 120})
                if select_all:
                    click_steps.append({"action": "keypress", "key": "ctrl+a"})
                if text_to_type:
                    type_step: dict = {"action": "type_text", "text": text_to_type}
                    in_m = str(input_method or "auto").strip().lower()
                    if in_m != "auto":
                        type_step["input_method"] = in_m
                    click_steps.append(type_step)
                if verify_before_enter and text_to_type:
                    click_steps.append({"action": "wait_ms", "ms": 80})
                    click_steps.append({"action": "verify_input_text", "expected": text_to_type})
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
                    if not changed and not act_res.get("clickedMenuItem"):
                        if cooperative:
                            self._emit_coop_released(hwnd, status_path, cancelled=False, focus_restored=focus_restored)
                        w_rect = _dh()._window_rect(hwnd)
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
                            **self._ocr_resilience_meta(ocr_res),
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
            w_rect = _dh()._window_rect(hwnd)
            bx, by, bw, bh = chosen["bounds"]
            out = dict(
                act_res,
                status=(
                    "right_clicked_and_selected_menu"
                    if act_res.get("clickedMenuItem")
                    else ("clicked_and_typed_live_text" if has_text_input else "clicked_live_text")
                ),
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
                **self._ocr_resilience_meta(ocr_res),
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
        stop_text: str = "",
        stop_regex: str = "",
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
        if not _dh()._user32.IsWindow(hwnd):
            return dict(ok=False, errorCode="window_closed", error="目标窗口已关闭")
        if _dh()._user32.IsIconic(hwnd):
            return dict(ok=False, errorCode="window_minimized", error="目标窗口已最小化，无法滚动读取")

        dir_l = "down" if str(direction or "up").strip().lower() == "down" else "up"
        max_pages = max(1, min(20, int(pages or 3)))
        wait_ms = max(80, min(1200, int(settle_ms or 260)))
        stop_text_norm = _OCR.normalize_match_key(stop_text) if str(stop_text or "").strip() else ""
        stop_re = None
        if str(stop_regex or "").strip():
            try:
                stop_re = re.compile(str(stop_regex))
            except re.error as exc:
                return dict(ok=False, errorCode="invalid_regex", error=f"stop_regex 正则无效：{exc}")
        w_rect = _dh()._window_rect(hwnd)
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
        is_chromium_win = _is_chromium_window(_dh()._window_class(hwnd), "")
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
        matched_stop_line = ""
        calibrated_delta: int | None = None
        bg_stalled_fallback_tried = False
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
        fg_orig_scroll = int(_dh()._user32.GetForegroundWindow() or 0) if (restore_focus or cooperative) else 0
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
                    # 异步懒加载列表（如微信拉取更早云端/本地聊天记录）可能短暂卡顿：先多等 350ms 复核一次再判触顶
                    if any_frame_moved and not reclaimed:
                        if not _sleep_settle(350):
                            reclaimed = True
                            reclaimed_reason = "physical_key_esc"
                            break
                        retry_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
                        if retry_cap.get("ok"):
                            retry_png = retry_cap.pop("_orig_png", b"")
                            retry_hash = retry_cap.get("frameHash", "")
                            retry_origin = tuple(retry_cap.get("cropOrigin") or [0, 0])
                            retry_pixel_unchanged = _frame_unchanged(retry_hash, retry_png, prev_hash, prev_png)
                            retry_ocr = None
                            retry_unchanged = retry_pixel_unchanged
                            if not retry_pixel_unchanged:
                                retry_ocr = self._ocr.recognize_png(retry_png, offset_xy=retry_origin, scale=ocr_scale)
                                if retry_ocr.get("ok") and hasattr(_OCR, "ocr_scroll_moved"):
                                    if _OCR.ocr_scroll_moved(prev_ocr_lines, retry_ocr.get("lines") or []) is False:
                                        retry_unchanged = True
                            if not retry_unchanged:
                                cap = retry_cap
                                last_cap = retry_cap
                                cur_hash = retry_hash
                                orig_png = retry_png
                                crop_origin = retry_origin
                                precomputed_ocr = retry_ocr
                                step_unchanged = False

                if step_idx > 0 and step_unchanged:
                    # 后台滚轮中途失效时（非已缓存原生控件），降级补发一次前台闪借滚轮再核对
                    if (
                        bg_wheel_mode is True
                        and not used_host_input
                        and not bg_stalled_fallback_tried
                        and not (known_bg_wheel_key and not is_chromium_win)
                        and any_frame_moved
                        and not reclaimed
                    ):
                        bg_stalled_fallback_tried = True
                        bg_wheel_mode = False
                        used_host_input = True
                        _record_attempt("flash_borrow")
                        fb_res = _run_host_scroll_step({"action": "scroll_at", "x": sx, "y": sy, "delta": delta}, first_step=False)
                        if not fb_res.get("ok"):
                            if fb_res.get("reclaimedByUser"):
                                reclaimed = True
                                reclaimed_reason = str(fb_res.get("reason") or "")
                            break
                        if cooperative and not _sleep_settle(wait_ms):
                            reclaimed = True
                            reclaimed_reason = "physical_key_esc"
                            break
                        fb_cap = self._capture_single_window_png(hwnd, crop, zoom_scale=1.0, include_raw_png=True)
                        if fb_cap.get("ok"):
                            fb_png = fb_cap.pop("_orig_png", b"")
                            fb_hash = fb_cap.get("frameHash", "")
                            fb_origin = tuple(fb_cap.get("cropOrigin") or [0, 0])
                            fb_pixel_unchanged = _frame_unchanged(fb_hash, fb_png, prev_hash, prev_png)
                            fb_ocr = None
                            fb_unchanged = fb_pixel_unchanged
                            if not fb_pixel_unchanged:
                                fb_ocr = self._ocr.recognize_png(fb_png, offset_xy=fb_origin, scale=ocr_scale)
                                if fb_ocr.get("ok") and hasattr(_OCR, "ocr_scroll_moved"):
                                    if _OCR.ocr_scroll_moved(prev_ocr_lines, fb_ocr.get("lines") or []) is False:
                                        fb_unchanged = True
                            if not fb_unchanged:
                                cap = fb_cap
                                last_cap = fb_cap
                                cur_hash = fb_hash
                                orig_png = fb_png
                                crop_origin = fb_origin
                                precomputed_ocr = fb_ocr
                                step_unchanged = False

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
                        err_code = str(ocr_res.get("errorCode") or ("ocr_policy_blocked" if ocr_res.get("ocrPolicyBlocked") else "ocr_unavailable"))
                        return dict(
                            ok=False,
                            errorCode=err_code,
                            inputOccupied=False,
                            **({"ocrTimeout": True} if ocr_res.get("ocrTimeout") else {}),
                            **({"ocrRestarted": True} if ocr_res.get("ocrRestarted") else {}),
                            **self._ocr_resilience_meta(ocr_res),
                            error=f"分页读取 OCR 失败：{ocr_res.get('error')}",
                        )
                    break
                ocr_lines_page = ocr_res.get("lines") or []
                # 首步翻页后根据实际 OCR 行纵向位移自适应校准步长，避免微信这类自绘列表一滚只挪 1 行
                if (
                    step_idx == 1
                    and wheel_delta is None
                    and prev_ocr_lines
                    and ocr_lines_page
                    and hasattr(_OCR, "estimate_ocr_scroll_shift")
                ):
                    shift_px = _OCR.estimate_ocr_scroll_shift(prev_ocr_lines, ocr_lines_page)
                    viewport_h = int(crop[3]) if crop else h
                    if shift_px is not None and 2.0 <= shift_px < 0.28 * viewport_h:
                        scale_factor = min(3.5, (0.55 * viewport_h) / max(1.0, shift_px))
                        new_mag = min(1200, max(abs(delta), int(round((abs(delta) * scale_factor) / 120.0)) * 120))
                        if new_mag > abs(delta):
                            delta = new_mag if dir_l == "up" else -new_mag
                            calibrated_delta = delta
                prev_ocr_lines = ocr_lines_page
                page_texts.append([ln["text"] for ln in ocr_lines_page])
                all_page_ocr_lines.extend(ocr_lines_page)

                if stop_text_norm or stop_re is not None:
                    def _norm_ocr_regex_text(raw_s: str) -> str:
                        # 折叠中文 OCR 常见的全角冒号/多余空格（如 `01 ： 24` -> `01:24`）及全角数字，确保标准正则可直接命中
                        trans = str.maketrans("０１２３４５６７８９：／－", "0123456789:/-")
                        s_n = str(raw_s or "").translate(trans)
                        s_n = re.sub(r"\s*([:/-])\s*", r"\1", s_n)
                        return re.sub(r"\s+", " ", s_n).strip()

                    for ln in ocr_lines_page:
                        ln_txt = str(ln.get("text") or "")
                        if not ln_txt:
                            continue
                        if (stop_text_norm and stop_text_norm in _OCR.normalize_match_key(ln_txt)) or (
                            stop_re is not None and (stop_re.search(ln_txt) or stop_re.search(_norm_ocr_regex_text(ln_txt)))
                        ):
                            matched_stop_line = ln_txt
                            break
                    if matched_stop_line:
                        break

                if step_idx >= max_pages:
                    break

                # 第一层：纯后台 WM_MOUSEWHEEL 试探（0 抢鼠标、0 抢焦点；对像素变化必须经 OCR 位移复核，防 GIF 动图误导）
                if try_background_wheel and not kb_page_mode and bg_wheel_mode is not False:
                    _record_attempt("background_wheel")
                    self._show_background_hud(hwnd, "后台操作中", ttl_sec=6.0)
                    w_now = _dh()._window_rect(hwnd)
                    sent_bg = _COOP.send_background_wheel(hwnd, w_now[0] + sx, w_now[1] + sy, delta, user32=_dh()._user32)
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
                    if _COOP.restore_foreground_window(fg_orig_scroll, hwnd, user32=_dh()._user32, kernel32=_kernel32):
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
        # 若第 0 页（初始画面）即已命中 stop_text / stop_regex 而无需滚轮，不标记 scrollNoEffect 或误导告警
        scroll_no_effect = bool((not reclaimed) and (not screen_changed) and (not matched_stop_line))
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
        title = _dh()._window_title(hwnd)
        if scroll_no_effect or (matched_stop_line and not screen_changed):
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
        if reclaimed:
            stop_reason = "reclaimed_by_user"
        elif matched_stop_line:
            stop_reason = "matched_stop_target"
        elif scroll_no_effect:
            stop_reason = "scroll_no_effect"
        elif reached_boundary:
            stop_reason = "reached_boundary"
        else:
            stop_reason = "max_pages_reached"

        return dict(
            ok=not reclaimed,
            status="reclaimed_by_user" if reclaimed else "scroll_read_completed",
            stopReason=stop_reason,
            **({"matchedStopLine": matched_stop_line} if matched_stop_line else {}),
            **({"calibratedDelta": calibrated_delta} if calibrated_delta is not None else {}),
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
