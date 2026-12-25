#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""暖池观测、总控团队驾驶舱聚合与 `/api/v2/cli-engines` HTTP 路由。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import re
import secrets
import uuid
from typing import Any

from .. import modot_mcp_server as MODOT_MCP
from .. import workbench as W
from .common import (
    ENGINE_IDS, _ENGINE_META, _PROBE_CACHE, _PROBE_CACHE_LOCK,
    _all_roster_presets, _builtin_roster_presets, _ce_attr,
    authorize_mcp_token, configure_user_path, detect_executable,
    enabled_mcp_groups, load_config, read_user_path, save_config,
)
from .mcp_bridge import dispatch_mcp_call

def _ce():
    from .. import cli_engines
    return cli_engines

def _enriched_warm_pool_status() -> dict[str, Any]:
    from .. import cli_warm_pool as _cwp
    snap = _cwp.all_pools_status()
    reg = W.registry()
    threads = reg.get("threads") if isinstance(reg.get("threads"), dict) else {}
    projects = reg.get("projects") if isinstance(reg.get("projects"), dict) else {}
    for row in snap.get("sessions") or []:
        cid = str(row.get("conversationId") or "")
        th = threads.get(cid) if isinstance(threads.get(cid), dict) else {}
        pid = str(th.get("projectId") or "")
        prj = projects.get(pid) if isinstance(projects.get(pid), dict) else {}
        row["title"] = str(th.get("title") or cid)[:80]
        row["projectId"] = pid
        row["projectName"] = str(prj.get("name") or "")[:60]
    return snap


def _build_team_cockpit_payload(sv) -> dict[str, Any]:
    """汇总全部多引擎总控→子会话编排树、实时状态、代码改动量与暖池内存快照。"""
    reg = W.registry()
    threads = reg.get("threads") if isinstance(reg.get("threads"), dict) else {}
    projects = reg.get("projects") if isinstance(reg.get("projects"), dict) else {}
    warm_snap = _enriched_warm_pool_status()
    warm_by_cid: dict[str, dict[str, Any]] = {}
    for ws in warm_snap.get("sessions") or []:
        cid_w = str(ws.get("conversationId") or "")
        if cid_w:
            warm_by_cid[cid_w] = ws

    def _thread_card(tid: str, th: dict[str, Any]) -> dict[str, Any]:
        pid = str(th.get("projectId") or "")
        prj = projects.get(pid) if isinstance(projects.get(pid), dict) else {}
        eb = th.get("engineBinding") if isinstance(th.get("engineBinding"), dict) else {}
        eng_kind = str(eb.get("kind") or "api")
        eng_id = str(eb.get("engine") or ("modot" if eng_kind == "api" else ""))
        model_id = str(eb.get("model") or eb.get("profileId") or "")
        rt_active = False
        sess_status = "idle"
        updated_at = float(th.get("updated") or th.get("created") or 0.0)
        try:
            d = sv._resolve_sid(tid) if sv else None
            if d:
                st_rt = W.RT.status(Path(d))
                rt_active = bool(st_rt.get("active"))
                s_json = W.read(Path(d) / "session.json") or {}
                if isinstance(s_json, dict):
                    sess_status = str(s_json.get("status") or ("running" if rt_active else "idle")).lower()
                    if s_json.get("updated"):
                        try:
                            updated_at = max(updated_at, datetime.fromisoformat(str(s_json["updated"]).replace(" ", "T")).timestamp())
                        except ValueError:
                            pass
        except Exception:
            pass
        if rt_active:
            state = "running"
        elif sess_status in {"failed", "error"}:
            state = "failed"
        elif sess_status in {"paused", "interrupted", "waiting", "attention", "approval"}:
            state = "attention"
        elif sess_status in {"success", "completed", "done"}:
            state = "completed"
        else:
            state = "idle"
        diff_s = th.get("lastDiffSummary") if isinstance(th.get("lastDiffSummary"), dict) else {}
        w_info = warm_by_cid.get(tid) or {}
        return {
            "id": tid,
            "title": str(th.get("title") or tid)[:100],
            "projectId": pid,
            "projectName": str(prj.get("name") or "")[:60],
            "engineKind": eng_kind,
            "engine": eng_id,
            "model": model_id,
            "branch": str(diff_s.get("branch") or th.get("branch") or ""),
            "worktree": bool(th.get("worktreePath") or th.get("worktreeMode") == "isolated"),
            "state": state,
            "added": int(diff_s.get("added") or 0),
            "removed": int(diff_s.get("removed") or 0),
            "filesChanged": int(diff_s.get("filesChanged") or 0),
            "updatedAt": updated_at,
            "archived": bool(th.get("archived")),
            "warm": {
                "active": bool(w_info.get("alive")),
                "busy": bool(w_info.get("busy")),
                "protocol": str(w_info.get("protocol") or ""),
                "ramMb": float(w_info.get("ramMb") or 0.0),
                "turnsServed": int(w_info.get("turnsServed") or 0),
                "idleSec": float(w_info.get("idleSec") or 0.0),
            } if w_info else None,
        }

    children_by_parent: dict[str, list[dict[str, Any]]] = {}
    all_cards: list[dict[str, Any]] = []
    for tid, th in threads.items():
        if not isinstance(th, dict) or th.get("deletionPending") or th.get("archived"):
            continue
        card = _thread_card(tid, th)
        all_cards.append(card)
        hf = th.get("handoffFrom") if isinstance(th.get("handoffFrom"), dict) else {}
        so = th.get("subtaskOf") if isinstance(th.get("subtaskOf"), dict) else {}
        parent_id = str(hf.get("conversationId") or so.get("parentId") or so.get("conversationId") or "").strip()
        if parent_id and parent_id != tid:
            children_by_parent.setdefault(parent_id, []).append(card)

    teams: list[dict[str, Any]] = []
    for pid, kids in children_by_parent.items():
        pth = threads.get(pid) if isinstance(threads.get(pid), dict) else {"title": pid}
        kids.sort(key=lambda c: (c["state"] != "running", -float(c["updatedAt"] or 0.0)))
        ctrl_card = _thread_card(pid, pth)
        teams.append({
            "controller": ctrl_card,
            "children": kids,
            "summary": {
                "total": len(kids),
                "running": sum(1 for c in kids if c["state"] == "running"),
                "completed": sum(1 for c in kids if c["state"] == "completed"),
                "failed": sum(1 for c in kids if c["state"] == "failed"),
                "attention": sum(1 for c in kids if c["state"] == "attention"),
                "totalAdded": sum(int(c["added"] or 0) for c in kids),
                "totalRemoved": sum(int(c["removed"] or 0) for c in kids),
            },
        })
    teams.sort(
        key=lambda t: (
            t["summary"]["running"] == 0 and t["controller"]["state"] != "running",
            -max([float(t["controller"]["updatedAt"] or 0.0), *[float(c["updatedAt"] or 0.0) for c in t["children"]]]),
        )
    )

    all_cards.sort(
        key=lambda c: (
            c["state"] != "running",
            not bool((c.get("warm") or {}).get("active")),
            -float(c.get("updatedAt") or 0.0),
        )
    )

    cfg = load_config()
    warm_engines_map = warm_snap.get("engines") if isinstance(warm_snap.get("engines"), dict) else {}
    engine_overview: list[dict[str, Any]] = []
    for eid in ENGINE_IDS:
        meta = _ENGINE_META.get(eid) or {}
        ecfg = (cfg.get("engines") or {}).get(eid) or {}
        # 优先复用探测缓存，避免驾驶舱每 5 秒轮询触发重复子进程探测
        cache_key = f"{eid}:{ecfg.get('executablePath', '')}"
        cached_row: dict[str, Any] | None = None
        with _PROBE_CACHE_LOCK:
            hit = _PROBE_CACHE.get(cache_key)
            if hit is None:
                hit = _PROBE_CACHE.get(eid)
            if hit:
                cached_row = hit[1]
        if cached_row is None:
            exe_p, _ = _ce_attr("detect_executable", detect_executable)(eid, configured_path=str(ecfg.get("executablePath") or ""))
            installed = bool(exe_p)
            auth_st = None
        else:
            installed = bool(cached_row.get("installed"))
            auth_st = cached_row.get("authStatus")
        w_eng = warm_engines_map.get(eid) if isinstance(warm_engines_map.get(eid), dict) else {}
        engine_overview.append({
            "id": eid,
            "name": str(meta.get("name") or eid),
            "shortBadge": str(meta.get("shortBadge") or eid),
            "installed": installed,
            "authenticated": auth_st.get("authenticated") if isinstance(auth_st, dict) else None,
            "roleNote": str(ecfg.get("roleNote") or ""),
            "costTier": str(ecfg.get("costTier") or ""),
            "warmSupported": eid in warm_engines_map,
            "warmProtocol": str(w_eng.get("protocol") or ("oneshot" if eid not in warm_engines_map else "")),
            "warmCount": int(w_eng.get("count") or 0),
            "warmBusy": int(w_eng.get("busyCount") or 0),
            "warmIdle": int(w_eng.get("idleCount") or 0),
            "warmMax": int(w_eng.get("maxSessions") or 0),
            "warmRamMb": float(w_eng.get("totalRamMb") or 0.0),
        })

    totals = {
        "runningSessions": sum(1 for c in all_cards if c["state"] == "running"),
        "activeSessionCount": len(all_cards),
        "teamCount": len(teams),
        "totalWorkers": sum(t["summary"]["total"] for t in teams),
        "installedEngines": sum(1 for e in engine_overview if e["installed"]),
        "totalEngines": len(engine_overview),
        "warmTotal": int(warm_snap.get("totalCount") or 0),
        "warmBusy": int(warm_snap.get("busyCount") or 0),
        "warmIdle": int(warm_snap.get("idleCount") or 0),
        "warmMax": int(warm_snap.get("maxTotal") or 0),
        "warmRamMb": float(warm_snap.get("totalRamMb") or 0.0),
    }
    return {
        "ok": True,
        "teams": teams[:24],
        "activeSessions": all_cards[:16],
        "engineOverview": engine_overview,
        "totals": totals,
        "warmPool": warm_snap,
        "rosterPresets": _all_roster_presets(cfg),
        "activeRosterPresetId": str(cfg.get("activeRosterPresetId") or ""),
    }


# ─────────────────────────── HTTP 路由：/api/v2/cli-engines/... ───────────────────────────

def route(method: str, parts: list[str], q: dict, b: dict, sv) -> tuple[int, dict[str, Any]]:
    from .. import agent_gateway

    origin = str(agent_gateway.origin or "")
    body = b if isinstance(b, dict) else {}

    # GET /api/v2/cli-engines
    if not parts and method == "GET":
        inc_q = ((q.get("quota") or ["0"])[0] if isinstance(q.get("quota"), list) else q.get("quota")) in {"1", "true"}
        refresh_v = (q.get("refresh") or ["0"])[0] if isinstance(q.get("refresh"), list) else q.get("refresh")
        force_v = (q.get("force") or ["0"])[0] if isinstance(q.get("force"), list) else q.get("force")
        force_q = str(refresh_v or "").lower() in {"1", "true"} or str(force_v or "").lower() in {"1", "true"}
        return 200, _ce().list_all_engines_summary(origin=origin, include_quota=inc_q, force=force_q)

    # GET /api/v2/cli-engines/warm-pool
    if parts == ["warm-pool"] and method == "GET":
        return 200, _enriched_warm_pool_status()

    # POST /api/v2/cli-engines/warm-pool/release（默认严格保护运行中任务，仅释放空闲暖进程）
    if parts == ["warm-pool", "release"] and method == "POST":
        from .. import cli_warm_pool as _cwp
        cid = str(body.get("conversationId") or "").strip()
        eid = str(body.get("engineId") or "").strip().lower()
        force_busy = bool(body.get("force", False))
        if cid:
            res_stat = _cwp.safe_release_conversation(cid, engine_id=eid, force=force_busy)
        else:
            # 只有显式传 force=True 才允许连运行中任务一起中止；其余情况一律只释放空闲暖进程
            idle_only = False if force_busy else True
            res_stat = _cwp.release_with_stats(engine_id=eid, idle_only=idle_only)
        released = int(res_stat.get("released") or 0)
        skipped_busy = int(res_stat.get("skippedBusy") or 0)
        snap = _enriched_warm_pool_status()
        snap["released"] = released
        snap["skippedBusy"] = skipped_busy
        if skipped_busy > 0 and released == 0:
            snap["notice"] = f"当前有 {skipped_busy} 个暖进程正在执行任务，已自动保护跳过（如需中止请先在对应会话点停止）"
        elif skipped_busy > 0:
            snap["notice"] = f"已安全回收 {released} 个空闲暖进程（已跳过 {skipped_busy} 个运行中任务）"
        elif released > 0:
            snap["notice"] = f"已安全回收 {released} 个空闲暖进程"
        else:
            snap["notice"] = "当前没有可回收的空闲暖进程"
        return 200, snap

    # GET /api/v2/cli-engines/team-cockpit
    if parts == ["team-cockpit"] and method == "GET":
        return 200, _build_team_cockpit_payload(sv)

    # GET /api/v2/cli-engines/roster-presets
    if parts == ["roster-presets"] and method == "GET":
        cfg = load_config()
        return 200, {
            "ok": True,
            "presets": _all_roster_presets(cfg),
            "activeRosterPresetId": str(cfg.get("activeRosterPresetId") or ""),
        }

    # POST /api/v2/cli-engines/roster-presets (新建或更新自定义编组预设)
    if parts == ["roster-presets"] and method == "POST":
        cfg = load_config()
        name = str(body.get("name") or "").strip()[:60]
        if not name:
            raise W.Problem("invalid_arguments", "请填写编组预设名称")
        pid = str(body.get("id") or "").strip()
        if not pid or pid.startswith("preset-"):
            pid = f"custom-{uuid.uuid4().hex[:8]}"
        engines_map = body.get("engines")
        if not isinstance(engines_map, dict):
            # 未显式传 engines 时，直接抓取当前配置里的各引擎角色与成本档位保存为预设
            engines_map = {
                eid: {
                    "roleNote": str((cfg.get("engines") or {}).get(eid, {}).get("roleNote") or ""),
                    "costTier": str((cfg.get("engines") or {}).get(eid, {}).get("costTier") or ""),
                }
                for eid in ENGINE_IDS
            }
        clean_eng: dict[str, dict[str, str]] = {}
        for ek, ev in engines_map.items():
            if isinstance(ev, dict):
                ct = str(ev.get("costTier") or "").strip().lower()
                clean_eng[str(ek).strip().lower()] = {
                    "roleNote": str(ev.get("roleNote") or "").strip()[:240],
                    "costTier": ct if ct in {"low", "medium", "high"} else "",
                }
        entry = {
            "id": pid,
            "name": name,
            "description": str(body.get("description") or "").strip()[:200],
            "engines": clean_eng,
        }
        existing_list = [p for p in (cfg.get("teamRosterPresets") or []) if isinstance(p, dict) and p.get("id") != pid]
        existing_list.append(entry)
        cfg["teamRosterPresets"] = existing_list[:24]
        cfg["activeRosterPresetId"] = pid
        save_config(cfg)
        return 200, {
            "ok": True,
            "preset": dict(entry, builtin=False),
            "presets": _all_roster_presets(cfg),
            "activeRosterPresetId": pid,
        }

    # POST /api/v2/cli-engines/roster-presets/apply
    if parts == ["roster-presets", "apply"] and method == "POST":
        cfg = load_config()
        pid = str(body.get("id") or "").strip()
        target = next((p for p in _all_roster_presets(cfg) if p["id"] == pid), None)
        if target is None:
            raise W.Problem("not_found", f"未找到团队编组预设：{pid}", 404)
        for eid, patch in (target.get("engines") or {}).items():
            if eid in ENGINE_IDS and isinstance(patch, dict):
                row = cfg["engines"].setdefault(eid, {})
                row["roleNote"] = str(patch.get("roleNote") or "").strip()[:240]
                ct = str(patch.get("costTier") or "").strip().lower()
                row["costTier"] = ct if ct in {"low", "medium", "high"} else ""
        cfg["activeRosterPresetId"] = pid
        save_config(cfg)
        return 200, _ce().list_all_engines_summary(origin=origin, include_quota=False)

    # POST /api/v2/cli-engines/roster-presets/delete
    if parts == ["roster-presets", "delete"] and method == "POST":
        cfg = load_config()
        pid = str(body.get("id") or "").strip()
        cfg["teamRosterPresets"] = [
            p for p in (cfg.get("teamRosterPresets") or [])
            if isinstance(p, dict) and str(p.get("id") or "") != pid
        ]
        if cfg.get("activeRosterPresetId") == pid:
            cfg["activeRosterPresetId"] = ""
        save_config(cfg)
        return 200, {
            "ok": True,
            "presets": _all_roster_presets(cfg),
            "activeRosterPresetId": str(cfg.get("activeRosterPresetId") or ""),
        }

    # POST /api/v2/cli-engines/config
    if parts == ["config"] and method == "POST":
        cfg = load_config()
        needs_reprobe = False
        if isinstance(body.get("engines"), dict):
            for eid, patch in body["engines"].items():
                if eid in ENGINE_IDS and isinstance(patch, dict):
                    row = cfg["engines"].setdefault(eid, {})
                    if "executablePath" in patch and str(patch["executablePath"] or "") != str(row.get("executablePath") or ""):
                        needs_reprobe = True
                    for k in ("enabled", "executablePath", "defaultModel", "defaultEffort"):
                        if k in patch:
                            row[k] = patch[k]
                    if "roleNote" in patch:
                        row["roleNote"] = str(patch["roleNote"] or "").strip()[:240]
                    if "costTier" in patch:
                        ct_v = str(patch["costTier"] or "").strip().lower()
                        row["costTier"] = ct_v if ct_v in {"low", "medium", "high"} else ""
                elif isinstance(patch, dict):
                    for c_row in cfg.get("customEngines") or []:
                        if str(c_row.get("id") or "").lower() == str(eid).lower():
                            if "roleNote" in patch:
                                c_row["roleNote"] = str(patch["roleNote"] or "").strip()[:240]
                            if "costTier" in patch:
                                ct_v = str(patch["costTier"] or "").strip().lower()
                                c_row["costTier"] = ct_v if ct_v in {"low", "medium", "high"} else ""
        if isinstance(body.get("apiRoles"), dict):
            api_roles_map = cfg.setdefault("apiRoles", {})
            for pid, rpatch in body["apiRoles"].items():
                if isinstance(pid, str) and pid.strip() and isinstance(rpatch, dict):
                    cur_r = dict(api_roles_map.get(pid.strip()) or {})
                    if "roleNote" in rpatch:
                        cur_r["roleNote"] = str(rpatch["roleNote"] or "").strip()[:240]
                    if "costTier" in rpatch:
                        ct_v = str(rpatch["costTier"] or "").strip().lower()
                        cur_r["costTier"] = ct_v if ct_v in {"low", "medium", "high"} else ""
                    api_roles_map[pid.strip()] = cur_r
        if isinstance(body.get("mcpGroups"), dict):
            for gk, val in body["mcpGroups"].items():
                if gk in MODOT_MCP.CAPABILITY_GROUPS and isinstance(val, bool):
                    cfg["mcpGroups"][gk] = val
        if isinstance(body.get("externalMcp"), dict):
            em = body["externalMcp"]
            if isinstance(em.get("enabled"), bool):
                cfg["externalMcp"]["enabled"] = em["enabled"]
                if em["enabled"] and not cfg["externalMcp"].get("token"):
                    cfg["externalMcp"]["token"] = "mmcp_ext_" + secrets.token_urlsafe(24)
            if em.get("rotateToken") is True:
                cfg["externalMcp"]["token"] = "mmcp_ext_" + secrets.token_urlsafe(24)
            if isinstance(em.get("defaultConversationId"), str):
                cfg["externalMcp"]["defaultConversationId"] = em["defaultConversationId"].strip()
        if isinstance(body.get("customEngines"), list):
            needs_reprobe = True
            clean = []
            for item in body["customEngines"][:16]:
                if isinstance(item, dict) and str(item.get("id") or "").strip() and str(item.get("executablePath") or "").strip():
                    clean.append({
                        "id": re.sub(r"[^a-zA-Z0-9_-]", "", str(item["id"]).strip().lower())[:32],
                        "name": str(item.get("name") or item["id"])[:64],
                        "executablePath": str(item["executablePath"]).strip(),
                        "args": [str(a) for a in (item.get("args") or [])][:16],
                        "promptFlag": str(item.get("promptFlag") or "-p"),
                        "modelFlag": str(item.get("modelFlag") or "--model"),
                        "effortFlag": str(item.get("effortFlag") or ""),
                        "resumeFlag": str(item.get("resumeFlag") or ""),
                        "defaultModel": str(item.get("defaultModel") or ""),
                        "defaultEffort": str(item.get("defaultEffort") or ""),
                        "enabled": bool(item.get("enabled", True)),
                    })
            cfg["customEngines"] = clean
        save_config(cfg)
        if needs_reprobe:
            _ce().invalidate_engine_probe_cache()
        return 200, _ce().list_all_engines_summary(origin=origin, include_quota=False)

    # GET /api/v2/cli-engines/<engine>/quota
    if len(parts) == 2 and parts[1] == "quota" and method == "GET":
        refresh_v = (q.get("refresh") or ["0"])[0] if isinstance(q.get("refresh"), list) else q.get("refresh")
        force_v = (q.get("force") or ["0"])[0] if isinstance(q.get("force"), list) else q.get("force")
        force_q = str(refresh_v or "").lower() in {"1", "true"} or str(force_v or "").lower() in {"1", "true"}
        return 200, _ce().get_engine_quota(parts[0], force=force_q)

    # GET /api/v2/cli-engines/<engine>/status
    if len(parts) == 2 and parts[1] == "status" and method == "GET":
        return 200, {"ok": True, "engine": _ce().probe_engine(parts[0], force=True, include_quota=True)}

    # POST /api/v2/cli-engines/<engine>/configure-path
    if len(parts) == 2 and parts[1] == "configure-path" and method == "POST":
        eid = parts[0]
        action = str(body.get("action") or "add").strip().lower()
        info = _ce().probe_engine(eid, force=True)
        directory = str(body.get("directory") or info.get("executableDir") or "").strip()
        res = configure_user_path(directory, action=action)
        _ce().invalidate_engine_probe_cache()
        return (200 if res.get("ok") else 400), dict(res, engine=_ce().probe_engine(eid, force=True))

    # POST /api/v2/cli-engines/<engine>/auth
    if len(parts) == 2 and parts[1] == "auth" and method == "POST":
        action = str(body.get("action") or "login").strip().lower()
        res = _ce().launch_official_auth(parts[0], action=action)
        return (200 if res.get("ok") else 400), res

    # GET /api/v2/cli-engines/<engine>/local-sessions
    if len(parts) == 2 and parts[1] == "local-sessions" and method == "GET":
        eid = parts[0]
        cwd_q = (q.get("cwd") or [""])[0] if isinstance(q.get("cwd"), list) else str(q.get("cwd") or "")
        cfg = load_config()
        ecfg = (cfg.get("engines") or {}).get(eid) or {}
        exe, _ = _ce_attr("detect_executable", detect_executable)(eid, configured_path=str(ecfg.get("executablePath") or ""))
        adapter = _ce().get_adapter(eid, cfg)
        return 200, {"ok": True, "engine": eid, "sessions": adapter.list_local_sessions(cwd=cwd_q, limit=50, exe_path=exe)}

    # GET /api/v2/cli-engines/<engine>/local-sessions/<session_id>
    if len(parts) == 3 and parts[1] == "local-sessions" and method == "GET":
        adapter = _ce().get_adapter(parts[0])
        res = adapter.read_local_session_preview(parts[2], limit=40)
        return (200 if res.get("ok") else 404), res

    # POST /api/v2/cli-engines/<engine>/attach-session
    if len(parts) == 2 and parts[1] == "attach-session" and method == "POST":
        eid = str(parts[0]).strip().lower()
        ext_sid = str(body.get("sessionId") or "").strip()
        if not ext_sid:
            raise W.Problem("invalid_arguments", "请指定要挂接的本机会话 sessionId")
        adapter = _ce().get_adapter(eid)
        preview = adapter.read_local_session_preview(ext_sid, limit=30)
        title = str(body.get("title") or (preview.get("title") if preview.get("ok") else "") or f"{eid} · {ext_sid[:8]}")[:100]
        project_id = body.get("projectId") or None
        binding = {
            "kind": "cli",
            "engine": eid,
            "model": str(body.get("model") or ""),
            "effort": str(body.get("effort") or ""),
            "externalSessionId": ext_sid,
            "attachedFromLocal": True,
        }
        code, item = W.conversation_route(
            "POST",
            ["conversations", "threads"],
            {},
            {"title": title, "projectId": project_id, "workFolder": not project_id, "engineBinding": binding},
            sv,
        )
        if code == 200 and preview.get("ok") and preview.get("messages"):
            # 把本机历史对话摘要写入只读回顾事件，让用户点开就能直接看到上下文，再发消息即走官方 resume
            try:
                d = sv._resolve_sid(item["id"])
                if d:
                    from ..session import Session
                    sess = Session(Path(d))
                    for m in preview["messages"]:
                        if m.get("role") == "user":
                            sess.emit("user", text=m.get("text") or "", importedFrom=eid)
                        elif m.get("role") == "assistant":
                            sess.emit("say", text=m.get("text") or "", importedFrom=eid)
            except Exception:
                pass
        return code, dict(item, ok=(code == 200), previewMessageCount=len(preview.get("messages") or []) if preview.get("ok") else 0)

    raise W.Problem("not_found", "没有这个外部 CLI 引擎接口", 404)
