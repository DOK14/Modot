#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面操控事件元信息（event_meta）与 `/api/v2/desktop/...` HTTP 路由。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from .. import desktop_backend as DB
from .. import desktop_coop as COOP
from .. import desktop_cursor as CURSOR
from .. import permissions as PERM
from .. import workbench as W
from ..filelock import atomic_json, read_text
from .wait_monitor import (
    _FOCUS_TARGET_LOCK, _LAST_FOCUS_BY_SESSION, _MONITOR_FRAME_CACHE,
    _MONITOR_FRAME_LOCK, _MONITOR_PREVIEW_SAVE_TS, _focus_dir, _load_focus,
    _merge_coop_focus, _read_focus_preview, _wait_dir, _write_focus_preview_bytes,
    clear_focus, resume_wait, stop_wait,
)

def event_meta(tool_name: str, args: dict | None, result: dict | None) -> dict | None:
    """为前端聊天时间线与悬浮 Dock 提取轻量、脱敏的桌面操作结构化元数据（不含 base64 截图本体）。"""
    if not isinstance(tool_name, str) or not tool_name.startswith("desktop_"):
        return None
    a = args if isinstance(args, dict) else {}
    r = result if isinstance(result, dict) else {}
    meta: dict = dict(tool=tool_name)
    target_id = r.get("targetId") or a.get("target_id")
    if isinstance(target_id, str) and target_id:
        meta["targetId"] = target_id
    for key in (
        "title", "app", "url", "windowState", "executionBackend", "isolatedInput",
        "inputOccupied", "focusStolenByApp", "reclaimedByUser", "status",
        "errorCode", "operationId", "until", "mode", "reason", "resumeHint",
        "highlightLabel", "diskBoundaryNotice", "sensitiveWindowWarning",
        "visionTranscribedBy", "snapshotVersion", "elevatedReady", "background",
        "loadFailed", "documentFound", "builtinBrowserStatus", "builtinBrowserError",
        "focusVisual",
    ):
        val = r.get(key)
        if val is not None and val != "":
            meta[key] = val
    if "background" not in meta and r.get("background") is False:
        meta["background"] = False
    if tool_name == "desktop_list_targets":
        targets = r.get("targets") if isinstance(r.get("targets"), list) else []
        meta["targetCount"] = int(r.get("targetCount") or len(targets))
        if isinstance(r.get("backends"), list):
            meta["backends"] = r["backends"][:8]
        # 仅在模型按明确关键词检索特定目标（query 非空）且命中多个同名窗口时才暴露消歧候选；
        # 空 query 的全局只读盘点由模型自行筛选，避免因本机常驻多开窗口（如双 Modot/浏览器）误弹交互选择卡。
        query = str(a.get("query") or "").strip() if isinstance(a, dict) else ""
        ambiguous = [t for t in targets if isinstance(t, dict) and t.get("ambiguityGroup")] if query else []
        if len(ambiguous) > 1:
            meta["ambiguousTargets"] = [
                {
                    "targetId": t.get("targetId"),
                    "title": t.get("title"),
                    "app": t.get("appName") or t.get("app"),
                    "pid": t.get("pid"),
                    "url": t.get("url"),
                    "backend": t.get("backend"),
                    "isolatedInput": bool(t.get("isolatedInput")),
                    "unsaved": bool(t.get("hasUnsavedHint") or t.get("unsaved")),
                    "windowState": t.get("state") or t.get("windowState"),
                    "elevated": bool(t.get("elevated")),
                    "ambiguityGroup": t.get("ambiguityGroup"),
                }
                for t in ambiguous[:12]
            ]
    elif tool_name == "desktop_observe":
        meta["captureMode"] = str(r.get("captureMode") or a.get("capture") or "none")
        meta["controlCount"] = int(r.get("controlCount") or len(r.get("controls") or []))
        img = r.get("image")
        if isinstance(img, dict) and (img.get("data_url") or img.get("width")):
            meta["imageSent"] = True
            if img.get("width"):
                meta["imageWidth"] = int(img["width"])
            if img.get("height"):
                meta["imageHeight"] = int(img["height"])
        else:
            meta["imageSent"] = False
    elif tool_name == "desktop_open_page":
        if a.get("url") and not meta.get("url"):
            meta["url"] = str(a["url"])[:300]
    elif tool_name == "desktop_act":
        # 回读结论与模型给出的动作说明分开，聊天卡不需要拿到输入框原文。
        if isinstance(r.get("valueMatched"), bool):
            meta["valueMatched"] = r["valueMatched"]
        if a.get("action"):
            meta["action"] = str(a["action"])
        elif isinstance(a.get("input_steps"), list) and a["input_steps"]:
            meta["action"] = f"input_steps({len(a['input_steps'])})"
        if a.get("highlight_label") and not meta.get("highlightLabel"):
            meta["highlightLabel"] = str(a["highlight_label"])[:160]
        if a.get("may_write_disk"):
            meta["mayWriteDisk"] = True
        if a.get("save_destination"):
            meta["saveDestination"] = str(a["save_destination"])[:240]
    elif tool_name in {"desktop_wait", "desktop_request_input"}:
        if a.get("watch_path") and not meta.get("watchPath"):
            meta["watchPath"] = str(a["watch_path"])[:240]
        elif r.get("watchPath"):
            meta["watchPath"] = str(r["watchPath"])[:240]
        if a.get("reason") and not meta.get("reason"):
            meta["reason"] = str(a["reason"])[:240]
        if a.get("resume_hint") and not meta.get("resumeHint"):
            meta["resumeHint"] = str(a["resume_hint"])[:240]
        facts = r.get("observedFacts")
        if isinstance(facts, dict) and facts:
            compact = {
                k: facts[k]
                for k in ("resumedBy", "note", "fileExists", "path", "sizeBytes", "windowClosed", "controlChanged")
                if k in facts and facts[k] is not None
            }
            if compact:
                meta["observedFacts"] = compact
    return meta


def route(method: str, parts: list[str], query: dict | None = None, body: dict | None = None, *, server=None):
    """挂载到 `/api/v2/desktop/...` 的 HTTP 路由（支持前端一键交回控制权、手动停止与查询等待态）。"""
    q = query if isinstance(query, dict) else {}
    b = body if isinstance(body, dict) else {}
    if parts == ["resume"] and method == "POST":
        sid = b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            raise W.Problem("invalid_arguments", "缺少 conversationId")
        return 200, resume_wait(sid.strip(), b.get("operationId"), str(b.get("note") or ""), server=server)
    if parts == ["stop"] and method == "POST":
        sid = b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            raise W.Problem("invalid_arguments", "缺少 conversationId")
        return 200, stop_wait(sid.strip(), b.get("operationId"), str(b.get("note") or ""))
    if parts == ["waits"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 200, dict(ok=True, waits=[], focus=None)
        from .. import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        wdir = _wait_dir(sdir)
        rows = []
        if wdir.is_dir():
            for p in sorted(wdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
                try:
                    rows.append(json.loads(read_text(p)))
                except (OSError, ValueError):
                    pass
        focus_state = _merge_coop_focus(sdir, _load_focus(sdir))
        # 超过 45 秒未更新的焦点态自动视为已过期（轮次结束或停止时会通过 clear_focus 立即清空）
        if focus_state and focus_state.get("active") and (time.time() - float(focus_state.get("updatedAt") or 0)) > 45.0:
            focus_state = dict(focus_state, active=False, stage="cleared", overlayVisibility="cleared")
        return 200, dict(ok=True, waits=rows, focus=focus_state)
    if parts == ["preview"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 404, dict(ok=False, error="缺少 conversationId")
        from .. import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        loaded = _read_focus_preview(sdir)
        if loaded is None:
            return 404, dict(ok=False, error="当前没有可用的桌面局部预览画面")
        raw, mime = loaded
        return 200, dict(
            ok=True,
            mime=mime,
            version=hashlib.sha1(raw).hexdigest()[:12],
            dataUrl=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
        )
    if parts == ["permissions"] and method == "GET":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().permissions()
        return 200, dict(
            ok=True,
            platform=sys.platform,
            permissions=dict(accessibility=True, screenRecording=True),
            capabilities=dict(
                canListWindows=True,
                canObserveControls=True,
                canBackgroundControl=True,
                canCaptureAndOcr=True,
                canLiveMonitor=True,
            ),
        )
    if parts == ["request-permission"] and method == "POST":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().request_permission(
                str(b.get("kind") or "accessibility"),
                open_settings=bool(b.get("openSettings", False)),
            )
        return 200, dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持弹窗请求系统隐私权限")
    if parts == ["open-permission-settings"] and method == "POST":
        if sys.platform == "darwin":
            return 200, DB.mac_host_backend().open_permission_settings(str(b.get("kind") or "accessibility"))
        return 200, dict(ok=False, errorCode="unsupported_platform", error="仅 macOS 支持跳转系统隐私设置")
    if parts == ["monitor-frame"] and method == "GET":
        q_sid = (q.get("conversationId") or [""])[0] if isinstance(q.get("conversationId"), list) else q.get("conversationId")
        q_live = (q.get("live") or ["1"])[0] if isinstance(q.get("live"), list) else q.get("live")
        sid = q_sid or b.get("conversationId")
        if not isinstance(sid, str) or not sid.strip():
            return 404, dict(ok=False, error="缺少 conversationId")
        from .. import paths
        sdir = paths.data_root() / "runs" / sid.strip()
        focus_state = _merge_coop_focus(sdir, _load_focus(sdir)) or {}
        target_id = str(focus_state.get("targetId") or "")
        live = str(q_live or "1") not in {"0", "false", "False"}
        if live and target_id.startswith(("win:", "mac:")) and focus_state.get("active") and focus_state.get("stage") != "cleared":
            now = time.monotonic()
            cached = None
            stale_cached = None
            cache_ttl = 0.45 if target_id.startswith("mac:") else 0.14
            with _MONITOR_FRAME_LOCK:
                entry = _MONITOR_FRAME_CACHE.get(target_id)
                if entry:
                    stale_cached = entry[1]
                    if (now - entry[0]) < cache_ttl:
                        cached = entry[1]
            if cached is None:
                monitor_backend = DB.resolve_backend(target_id) or DB.host_backend()
                frame = monitor_backend.capture_monitor_frame(target_id, max_width=784) if hasattr(monitor_backend, "capture_monitor_frame") else dict(ok=False)
                if frame.get("ok"):
                    with _MONITOR_FRAME_LOCK:
                        _MONITOR_FRAME_CACHE[target_id] = (now, frame)
                        if len(_MONITOR_FRAME_CACHE) > 8:
                            _MONITOR_FRAME_CACHE.pop(next(iter(_MONITOR_FRAME_CACHE)), None)
                    cached = frame
                elif (frame.get("busy") or frame.get("errorCode") == "capture_blank_frame") and stale_cached and stale_cached.get("ok"):
                    cached = stale_cached
            if cached and cached.get("ok"):
                live_focus = dict(focus_state)
                if cached.get("windowBounds"):
                    live_focus["targetBounds"] = cached["windowBounds"]
                if cached.get("windowState"):
                    live_focus["windowState"] = cached["windowState"]
                    if cached["windowState"] == "visible_background":
                        live_focus["overlayVisibility"] = "occluded"
                    elif cached["windowState"] == "visible":
                        live_focus["overlayVisibility"] = "visible"
                    elif cached["windowState"] == "minimized":
                        live_focus["overlayVisibility"] = "minimized"
                if cached.get("title"):
                    live_focus["title"] = str(cached["title"])[:140]
                if cached.get("dataUrl"):
                    should_persist = not bool(focus_state.get("hasPreview"))
                    with _MONITOR_FRAME_LOCK:
                        last_saved = _MONITOR_PREVIEW_SAVE_TS.get(sid.strip(), 0.0)
                        if should_persist or (now - last_saved) >= 2.0:
                            _MONITOR_PREVIEW_SAVE_TS[sid.strip()] = now
                            should_persist = True
                    if should_persist:
                        written = _write_focus_preview_bytes(sdir, str(cached["dataUrl"]))
                        if written is not None:
                            ver, mime = written
                            live_focus["hasPreview"] = True
                            live_focus["previewVersion"] = ver
                            live_focus["previewMime"] = mime
                            try:
                                stored = _load_focus(sdir)
                                if stored and stored.get("targetId") == target_id:
                                    stored["hasPreview"] = True
                                    stored["previewVersion"] = ver
                                    stored["previewMime"] = mime
                                    atomic_json(_focus_dir(sdir) / "latest.json", stored)
                            except Exception:
                                pass
                return 200, dict(
                    cached,
                    live=True,
                    focus=live_focus,
                )
        loaded = _read_focus_preview(sdir)
        if loaded is not None:
            raw, mime = loaded
            return 200, dict(
                ok=True,
                live=False,
                mime=mime,
                version=hashlib.sha1(raw).hexdigest()[:12],
                dataUrl=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
                focus=focus_state,
            )
        return 200, dict(ok=False, error="当前没有可用的实时画面", focus=focus_state)
    if parts == ["clear-focus"] and method == "POST":
        sid = str(b.get("conversationId") or "").strip()
        sdir = None
        if sid:
            from .. import paths
            cand = paths.data_root() / "runs" / sid
            if cand.is_dir():
                sdir = cand
        clear_focus(sdir)
        return 200, dict(ok=True, cleared=True)
    raise W.Problem("not_found", "没有此桌面接口", 404)
