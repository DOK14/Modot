#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""桌面操控事件元信息（event_meta）与 `/api/v2/desktop/...` HTTP 路由。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.parse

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
    clear_focus, export_trace_to_cu_bench_case, is_valid_trace_step_id,
    load_trace, read_trace_frame, resume_wait, stop_wait,
)

_SAFE_TRACE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_ISO_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _is_valid_isolated_session_id(session_id: str) -> bool:
    clean = str(session_id or "").strip()
    return bool(clean and ".." not in clean and "/" not in clean and "\\" not in clean and _SAFE_ISO_SID_RE.fullmatch(clean))


def _get_isolated_backend():
    fn = getattr(DB, "isolated_backend", None) or getattr(DB, "isolated_desktop_backend", None)
    if callable(fn):
        return fn()
    from . import isolated_backend as _ib
    return _ib.isolated_backend()


def _json_no_store_http(code: int, payload: dict) -> tuple[int, dict[str, str], bytes]:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return int(code), {
        "Cache-Control": "no-store",
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(raw)),
    }, raw


def read_isolated_frame_http(session_id: str, *, as_json: bool = False) -> tuple[int, dict[str, str], bytes]:
    """Return raw HTTP (status, headers, body) with Cache-Control: no-store for an isolated desktop PiP frame."""
    sid = str(session_id or "").strip()
    if not _is_valid_isolated_session_id(sid):
        return _json_no_store_http(400, {
            "ok": False,
            "code": "invalid_session_id",
            "errorCode": "invalid_session_id",
            "error": "无效的隔离桌面会话编号",
        })
    backend = _get_isolated_backend()
    if hasattr(backend, "capture_frame_http"):
        code, hdrs, raw = backend.capture_frame_http(sid, as_json=bool(as_json))
        out_hdrs = {k: v for k, v in (hdrs or {}).items() if k.lower() != "cache-control"}
        out_hdrs["Cache-Control"] = "no-store"
        out_hdrs.setdefault("Content-Length", str(len(raw)))
        return int(code), out_hdrs, raw

    code, meta, raw_bytes = backend.capture_frame(sid)
    meta_d = dict(meta) if isinstance(meta, dict) else {}
    if meta_d.get("sensitive") or meta_d.get("code") == "sensitive_frame_shielded":
        shield = {
            "ok": False,
            "code": "sensitive_frame_shielded",
            "errorCode": "sensitive_frame_shielded",
            "sensitive": True,
            "sessionId": meta_d.get("sessionId") or sid,
            "targetId": meta_d.get("targetId") or "",
            "paused": bool(meta_d.get("paused", False)),
            "updatedAt": meta_d.get("updatedAt"),
            "error": str(meta_d.get("error") or "隔离桌面当前位于敏感窗口，画中画预览已自动遮蔽"),
        }
        return _json_no_store_http(403, shield)
    if int(code) != 200 or raw_bytes is None:
        err_code = str(meta_d.get("code") or meta_d.get("errorCode") or "frame_unavailable")
        meta_d.setdefault("ok", False)
        meta_d.setdefault("code", err_code)
        meta_d.setdefault("errorCode", err_code)
        meta_d.pop("imageBase64", None)
        meta_d.pop("dataUrl", None)
        return _json_no_store_http(int(code) if int(code) >= 400 else 404, meta_d)

    mime = str(meta_d.get("mime") or "image/png")
    if as_json:
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        payload = {
            **meta_d,
            "ok": True,
            "sessionId": meta_d.get("sessionId") or sid,
            "mime": mime,
            "imageBase64": b64,
            "dataUrl": f"data:{mime};base64,{b64}",
            "sensitive": False,
            "inputOccupied": False,
            "focusStolen": False,
        }
        return _json_no_store_http(200, payload)
    return 200, {
        "Cache-Control": "no-store",
        "Content-Type": mime,
        "Content-Length": str(len(raw_bytes)),
    }, raw_bytes


def _handle_isolated_route(method: str, parts: list[str], q: dict, b: dict, *, server=None):
    """Handle `/api/v2/desktop/isolated/*` endpoints (auth & RBAC enforced by bin/server.py)."""
    _ = server
    backend = _get_isolated_backend()
    # 1. GET /api/v2/desktop/isolated/status
    if method == "GET" and parts == ["isolated", "status"]:
        return 200, backend.status()

    # 2. POST /api/v2/desktop/isolated/sessions
    if method == "POST" and parts == ["isolated", "sessions"]:
        provider = str(b.get("provider") or "auto").strip() or "auto"
        resolution = str(b.get("resolution") or "1280x800").strip() or "1280x800"
        launch_command = str(
            b.get("launchCommand") if b.get("launchCommand") is not None else (b.get("launch_command") or "")
        )
        bridge_url = str(
            b.get("bridgeUrl") if b.get("bridgeUrl") is not None else (b.get("bridge_url") or "")
        ).strip()
        bridge_token = str(
            b.get("bridgeToken") if b.get("bridgeToken") is not None else (b.get("bridge_token") or "")
        ).strip()
        conversation_id = str(
            b.get("conversationId") if b.get("conversationId") is not None else (b.get("conversation_id") or "")
        ).strip()
        res = backend.start_session(
            provider=provider,
            resolution=resolution,
            launch_command=launch_command,
            bridge_url=bridge_url,
            bridge_token=bridge_token,
            conversation_id=conversation_id,
        )
        code = int(res.get("statusCode") or (200 if res.get("ok") else 400))
        return code, res

    # 3. POST /api/v2/desktop/isolated/sessions/<id>/stop OR DELETE /api/v2/desktop/isolated/sessions/<id>
    if (
        (method == "POST" and len(parts) == 4 and parts[1] == "sessions" and parts[3] == "stop")
        or (method == "DELETE" and len(parts) == 3 and parts[1] == "sessions")
    ):
        sid = urllib.parse.unquote(parts[2]).strip()
        if not _is_valid_isolated_session_id(sid):
            return 400, {
                "ok": False,
                "code": "invalid_session_id",
                "errorCode": "invalid_session_id",
                "error": "无效的隔离桌面会话编号",
            }
        res = backend.stop_session(sid)
        code = int(res.get("statusCode") or (200 if res.get("ok") else 400))
        return code, res

    # 4. POST /api/v2/desktop/isolated/sessions/<id>/control
    if method == "POST" and len(parts) == 4 and parts[1] == "sessions" and parts[3] == "control":
        sid = urllib.parse.unquote(parts[2]).strip()
        if not _is_valid_isolated_session_id(sid):
            return 400, {
                "ok": False,
                "code": "invalid_session_id",
                "errorCode": "invalid_session_id",
                "error": "无效的隔离桌面会话编号",
            }
        action = str(b.get("action") or "").strip().lower()
        if action not in {"pause", "resume", "stop"}:
            return 400, {
                "ok": False,
                "code": "invalid_action",
                "errorCode": "invalid_action",
                "error": "action 仅支持 pause、resume 或 stop",
            }
        res = backend.control_session(sid, action)
        default_err = 404 if res.get("code") == "session_not_found" else 400
        code = int(res.get("statusCode") or (200 if res.get("ok") else default_err))
        return code, res

    # 5. GET /api/v2/desktop/isolated/sessions/<id>/frame (direct Python route() fallback; HTTP handled via read_isolated_frame_http)
    if method == "GET" and len(parts) == 4 and parts[1] == "sessions" and parts[3] == "frame":
        sid = urllib.parse.unquote(parts[2]).strip()
        if not _is_valid_isolated_session_id(sid):
            return 400, {
                "ok": False,
                "code": "invalid_session_id",
                "errorCode": "invalid_session_id",
                "error": "无效的隔离桌面会话编号",
            }
        if hasattr(backend, "capture_frame_json"):
            return backend.capture_frame_json(sid)
        code, _hdrs, raw = read_isolated_frame_http(sid, as_json=True)
        return code, json.loads(raw.decode("utf-8"))

    return None


def _query_param(q: dict, key: str, default: str = "") -> str:
    val = q.get(key)
    if isinstance(val, list):
        return str(val[0]) if val else default
    if val is None:
        return default
    return str(val)


def _resolve_trace_session_dir(sid: str, *, server=None) -> Path | None:
    clean = str(sid or "").strip()
    if not clean or ".." in clean or "/" in clean or "\\" in clean or not _SAFE_TRACE_SID_RE.fullmatch(clean):
        return None
    if server is not None and hasattr(server, "_resolve_sid"):
        try:
            resolved = server._resolve_sid(clean)
            if resolved is not None:
                return Path(resolved)
        except Exception:
            pass
    from .. import paths
    runs_root = (paths.data_root() / "runs").resolve()
    cand = (runs_root / clean).resolve()
    if not cand.is_relative_to(runs_root):
        return None
    return cand


def read_trace_frame_http(session_dir, step_id: str) -> tuple[int, dict[str, str], bytes]:
    """Return raw HTTP (status, headers, body) with Cache-Control: no-store for a trace thumbnail."""
    no_store = {"Cache-Control": "no-store"}
    if not is_valid_trace_step_id(step_id):
        payload = json.dumps({"ok": False, "code": "invalid_step_id", "error": "无效的轨迹步骤编号"}, ensure_ascii=False).encode("utf-8")
        return 400, {**no_store, "Content-Type": "application/json; charset=utf-8"}, payload
    frame = read_trace_frame(session_dir, step_id)
    if frame is None:
        payload = json.dumps({"ok": False, "code": "frame_not_found", "error": "当前步骤没有可用缩略图或已脱敏"}, ensure_ascii=False).encode("utf-8")
        return 404, {**no_store, "Content-Type": "application/json; charset=utf-8"}, payload
    raw, mime = frame
    return 200, {**no_store, "Content-Type": mime, "Content-Length": str(len(raw))}, raw


def _handle_trace_route(method: str, parts: list[str], q: dict, b: dict, *, server=None):
    """Handle `/api/v2/desktop/trace...` endpoints (auth-protected by bin/server.py)."""
    # 1. GET /api/v2/desktop/trace?conversationId=<sid> OR GET /api/v2/desktop/trace/<sid>
    if method == "GET" and (
        parts == ["trace"]
        or (len(parts) == 2 and parts[0] == "trace" and parts[1] not in {"frame", "export-bench"})
    ):
        sid = parts[1] if len(parts) == 2 else _query_param(q, "conversationId")
        sdir = _resolve_trace_session_dir(sid, server=server)
        if sdir is None:
            return 400, dict(ok=False, code="invalid_conversation_id", error="无效的 conversationId")
        raw_limit = _query_param(q, "limit", "100")
        try:
            limit = max(1, min(500, int(raw_limit)))
        except ValueError:
            limit = 100
        trace = load_trace(sdir, limit=limit)
        quoted_sid = urllib.parse.quote(sid.strip(), safe="")
        steps_out = []
        for st in trace["steps"]:
            row = dict(st)
            step_id = str(row.get("stepId") or "")
            row["frameUrl"] = (
                f"/api/v2/desktop/trace/{quoted_sid}/frame/{urllib.parse.quote(step_id, safe='')}"
                if row.get("hasThumbnail") and is_valid_trace_step_id(step_id)
                else None
            )
            steps_out.append(row)
        return 200, dict(
            ok=True,
            conversationId=sid.strip(),
            steps=steps_out,
            totalSteps=trace["totalSteps"],
            totalBytes=trace["totalBytes"],
            maxSteps=trace["maxSteps"],
            maxBytes=trace["maxBytes"],
        )

    # 2. GET /api/v2/desktop/trace/frame?conversationId=<sid>&stepId=<id>
    #    OR GET /api/v2/desktop/trace/<sid>/frame/<step_id>
    if method == "GET" and (
        parts == ["trace", "frame"]
        or (len(parts) >= 3 and parts[0] == "trace" and parts[2] == "frame")
    ):
        if parts == ["trace", "frame"]:
            sid = _query_param(q, "conversationId")
            step_id = _query_param(q, "stepId")
        else:
            sid = parts[1]
            step_id = "/".join(parts[3:])
        sdir = _resolve_trace_session_dir(sid, server=server)
        if sdir is None:
            return 400, dict(ok=False, code="invalid_conversation_id", error="无效的 conversationId")
        if not is_valid_trace_step_id(step_id):
            return 400, dict(ok=False, code="invalid_step_id", error="无效的轨迹步骤编号")
        frame = read_trace_frame(sdir, step_id)
        if frame is None:
            return 404, dict(ok=False, code="frame_not_found", error="当前步骤没有可用缩略图或已脱敏")
        raw, mime = frame
        return 200, dict(
            ok=True,
            stepId=step_id,
            mime=mime,
            bytes=len(raw),
            sha256=hashlib.sha256(raw).hexdigest()[:16],
            cacheControl="no-store",
            dataUrl=f"data:{mime};base64," + base64.b64encode(raw).decode("ascii"),
        )

    # 3. POST /api/v2/desktop/trace/export-bench OR POST /api/v2/desktop/trace/<sid>/export-bench
    if method == "POST" and (
        parts == ["trace", "export-bench"]
        or (len(parts) == 3 and parts[0] == "trace" and parts[2] == "export-bench")
    ):
        sid = parts[1] if len(parts) == 3 else (str(b.get("conversationId") or "").strip() or _query_param(q, "conversationId"))
        sdir = _resolve_trace_session_dir(sid, server=server)
        if sdir is None:
            return 400, dict(ok=False, code="invalid_conversation_id", error="无效的 conversationId")
        bench_case = export_trace_to_cu_bench_case(
            sdir,
            title=str(b.get("title") or ""),
            category=str(b.get("category") or "electron_app"),
            task_id=str(b.get("taskId") or b.get("task_id") or ""),
        )
        filename = f"{bench_case['task']['id']}.cu-bench.json"
        return 200, dict(ok=True, filename=filename, benchCase=bench_case)

    return None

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
        "inputOccupied", "focusStolen", "focusStolenByApp", "reclaimedByUser", "status",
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
        if live and target_id.startswith(("win:", "mac:", "iso:")) and focus_state.get("active") and focus_state.get("stage") != "cleared":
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
                if (
                    frame.get("sensitive")
                    or frame.get("sensitiveWindow")
                    or frame.get("code") == "sensitive_frame_shielded"
                    or frame.get("errorCode") == "sensitive_frame_shielded"
                ):
                    return 403, dict(
                        ok=False,
                        code="sensitive_frame_shielded",
                        errorCode="sensitive_frame_shielded",
                        sensitive=True,
                        error=str(frame.get("error") or "隔离桌面当前位于敏感窗口，画中画预览已自动遮蔽"),
                        focus=focus_state,
                    )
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
    if parts and parts[0] == "isolated":
        handled = _handle_isolated_route(method, parts, q, b, server=server)
        if handled is not None:
            return handled
    if parts and parts[0] == "trace":
        handled = _handle_trace_route(method, parts, q, b, server=server)
        if handled is not None:
            return handled
    raise W.Problem("not_found", "没有此桌面接口", 404)
