#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot Local MCP 后端分发桥（反向向外部官方 CLI 暴露桌面操控、记忆、Atlas、定时任务与子会话派工）。"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import threading
import time
import uuid
from typing import Any, Callable

from .. import modot_mcp_server as MODOT_MCP
from .. import workbench as W
from ..core_runtime import tool_python
from .common import (
    ENGINE_IDS, _MCP_SESSION_TOKENS, _MCP_TOKENS_LOCK,
    _all_roster_presets, enabled_mcp_groups, load_config,
)

build_mcp_visual_summary = MODOT_MCP.build_mcp_visual_summary

_MCP_CANCEL_LOCK = threading.Lock()
_MCP_ACTIVE_CANCELS: dict[str, dict[str, Any]] = {}
_MCP_CANCELLED_TOKENS: dict[str, tuple[float, str]] = {}
_MCP_CANCEL_TTL_SEC = 60.0

_MCP_DESKTOP_BUDGET_LOCK = threading.Lock()
_MCP_DESKTOP_BUDGETS: dict[tuple[str, str], MODOT_MCP.McpDesktopSessionBudget] = {}
_MAX_MCP_DESKTOP_BUDGETS = 64


def _prune_cancelled_tokens_locked() -> None:
    now = time.monotonic()
    stale = [k for k, (ts, _r) in _MCP_CANCELLED_TOKENS.items() if now - ts > _MCP_CANCEL_TTL_SEC]
    for k in stale:
        _MCP_CANCELLED_TOKENS.pop(k, None)
    while len(_MCP_CANCELLED_TOKENS) > 512:
        _MCP_CANCELLED_TOKENS.pop(next(iter(_MCP_CANCELLED_TOKENS)), None)


def register_mcp_cancel_event(
    cancel_token: str = "",
    *,
    conversation_id: str = "",
    run_id: str = "",
) -> tuple[str, threading.Event, str]:
    """为在途 MCP 工具调用注册可中断事件（兼容提前到达的取消信号）。"""
    tok = str(cancel_token or "").strip() or f"mcpc_{uuid.uuid4().hex[:16]}"
    ev = threading.Event()
    reason = ""
    with _MCP_CANCEL_LOCK:
        _prune_cancelled_tokens_locked()
        prev = _MCP_CANCELLED_TOKENS.get(tok)
        if prev is not None:
            reason = prev[1]
            ev.set()
        _MCP_ACTIVE_CANCELS[tok] = {
            "event": ev,
            "conversationId": str(conversation_id or ""),
            "runId": str(run_id or ""),
            "reason": reason,
            "createdAt": time.monotonic(),
        }
    return tok, ev, reason


def cancel_mcp_call(
    cancel_token: str = "",
    *,
    conversation_id: str = "",
    run_id: str = "",
    reason: str = "cancelled",
) -> int:
    """按 cancelToken 或 (conversationId, runId) 立即中断在途 MCP 工具调用。"""
    tok = str(cancel_token or "").strip()
    cid = str(conversation_id or "").strip()
    rid = str(run_id or "").strip()
    rsn = str(reason or "cancelled")[:160]
    hit = 0
    with _MCP_CANCEL_LOCK:
        _prune_cancelled_tokens_locked()
        if tok:
            _MCP_CANCELLED_TOKENS[tok] = (time.monotonic(), rsn)
            entry = _MCP_ACTIVE_CANCELS.get(tok)
            if entry is not None:
                entry["reason"] = rsn
                entry["event"].set()
                hit += 1
        elif cid:
            for entry in _MCP_ACTIVE_CANCELS.values():
                if entry.get("conversationId") != cid:
                    continue
                if rid and entry.get("runId") and entry.get("runId") != rid:
                    continue
                entry["reason"] = rsn
                entry["event"].set()
                hit += 1
    return hit


def unregister_mcp_cancel_event(cancel_token: str) -> None:
    if not cancel_token:
        return
    with _MCP_CANCEL_LOCK:
        _MCP_ACTIVE_CANCELS.pop(cancel_token, None)


def _get_mcp_desktop_budget(
    conv_id: str,
    run_id: str,
    *,
    max_per_call_images: int | None = None,
    max_session_images: int | None = None,
    max_turn_image_b64: int | None = None,
) -> MODOT_MCP.McpDesktopSessionBudget:
    key = (str(conv_id or ""), str(run_id or "default"))
    with _MCP_DESKTOP_BUDGET_LOCK:
        budget = _MCP_DESKTOP_BUDGETS.get(key)
        if budget is None:
            budget = MODOT_MCP.McpDesktopSessionBudget(
                max_per_call_images=max_per_call_images,
                max_session_images=max_session_images,
                max_turn_image_b64=max_turn_image_b64,
            )
            _MCP_DESKTOP_BUDGETS[key] = budget
            while len(_MCP_DESKTOP_BUDGETS) > _MAX_MCP_DESKTOP_BUDGETS:
                _MCP_DESKTOP_BUDGETS.pop(next(iter(_MCP_DESKTOP_BUDGETS)), None)
        else:
            if max_per_call_images is not None:
                budget.max_per_call_images = max(0, int(max_per_call_images))
            if max_session_images is not None:
                budget.max_session_images = max(0, int(max_session_images))
            if max_turn_image_b64 is not None:
                budget.max_turn_image_b64 = max(0, int(max_turn_image_b64))
        return budget


def reset_mcp_desktop_budget(conversation_id: str = "", run_id: str = "") -> None:
    """清理指定会话/轮次（或全部）的 MCP 桌面截图与观测配额计数。"""
    cid = str(conversation_id or "").strip()
    rid = str(run_id or "").strip()
    with _MCP_DESKTOP_BUDGET_LOCK:
        if not cid:
            _MCP_DESKTOP_BUDGETS.clear()
            return
        drop = [
            k for k in _MCP_DESKTOP_BUDGETS
            if k[0] == cid and (not rid or k[1] == rid)
        ]
        for k in drop:
            _MCP_DESKTOP_BUDGETS.pop(k, None)


def _is_text_only_mcp_caller(auth_ctx: dict[str, Any], body: dict[str, Any]) -> bool:
    for src in (body, auth_ctx):
        if not isinstance(src, dict):
            continue
        if src.get("textOnly") is True:
            return True
        if src.get("visionCapable") is False or src.get("supportsVision") is False:
            return True
        if src.get("visionCapable") is True or src.get("supportsVision") is True:
            return False
    return MODOT_MCP._env_is_text_only()


def _make_desktop_stop_fn(
    auth_ctx: dict[str, Any],
    body: dict[str, Any],
    conv_id: str,
    resolved_run_id: str,
    directory: Path,
    sv: Any,
    validate_live: Callable[[], None],
    cancel_event: threading.Event,
    outer_stop: Callable[[], bool] | None,
) -> tuple[Callable[[], bool], Callable[[], str]]:
    """构造面向 MCP 桌面工具的实时停止钩子（聚合取消事件、父轮 StopWatch、令牌吊销、进程退出与超时）。"""
    from .. import control as CTRL

    watch = CTRL.StopWatch(CTRL.path(directory))
    is_external = bool(auth_ctx.get("external"))
    has_live_token = bool(str(auth_ctx.get("token") or "").strip() or auth_ctx.get("createdAt") is not None)
    initial_rt_active = False
    if not is_external and not has_live_token:
        try:
            initial_rt_active = bool(W.RT.status(directory).get("active"))
        except Exception:
            initial_rt_active = False

    body_cancel_ev = body.get("cancelEvent") if isinstance(body.get("cancelEvent"), threading.Event) else None
    auth_stop_fn = auth_ctx.get("stopFn") if callable(auth_ctx.get("stopFn")) else None
    deadline: float | None = None
    raw_timeout_ms = body.get("timeoutMs")
    if raw_timeout_ms is not None:
        try:
            t_ms = float(raw_timeout_ms)
            if t_ms > 0:
                deadline = time.monotonic() + max(0.05, t_ms / 1000.0)
        except (TypeError, ValueError):
            deadline = None

    state = {"stopped": False, "reason": "", "last_live_check": 0.0}

    def _trip(why: str) -> bool:
        if not state["stopped"]:
            state["stopped"] = True
            state["reason"] = why or "stopped"
        return True

    def should_stop() -> bool:
        if state["stopped"]:
            return True
        if cancel_event.is_set():
            return _trip("mcp_request_cancelled")
        if body_cancel_ev is not None and body_cancel_ev.is_set():
            return _trip("mcp_request_cancelled")
        if outer_stop is not None:
            try:
                if outer_stop():
                    return _trip("caller_stopped")
            except Exception:
                pass
        if auth_stop_fn is not None:
            try:
                if auth_stop_fn():
                    return _trip("turn_stopped")
            except Exception:
                pass
        if deadline is not None and time.monotonic() >= deadline:
            return _trip("mcp_request_timeout")
        if watch.immediate():
            return _trip(watch.why() or "parent_turn_stopped")

        now = time.monotonic()
        if (now - state["last_live_check"]) >= 0.025:
            state["last_live_check"] = now
            proc = getattr(sv, "PROCS", {}).get(conv_id) if sv is not None else None
            if proc is not None and hasattr(proc, "poll") and proc.poll() is not None:
                return _trip("parent_process_exited")
            if has_live_token:
                try:
                    validate_live()
                except Exception as exc:
                    return _trip(str(getattr(exc, "message", exc) or "expired_run"))
            elif initial_rt_active and not is_external:
                try:
                    st = W.RT.status(directory)
                    if not st.get("active"):
                        return _trip("parent_run_inactive")
                    if resolved_run_id and st.get("run_id") and st.get("run_id") != resolved_run_id:
                        return _trip("parent_run_rotated")
                except Exception:
                    pass
        return False

    return should_stop, (lambda: str(state["reason"] or "stopped"))


def _ce():
    from .. import cli_engines
    return cli_engines


def _project_auth_status(raw_auth: Any) -> dict[str, Any] | None:
    if not isinstance(raw_auth, dict):
        return None
    logged_in = raw_auth.get("loggedIn")
    if logged_in is None:
        logged_in = raw_auth.get("authenticated")
    out: dict[str, Any] = {"loggedIn": bool(logged_in) if logged_in is not None else None}
    reason = str(raw_auth.get("reason") or raw_auth.get("detail") or "").strip()
    if reason:
        from ..evidence_redaction import redact

        out["reason"] = redact(reason[:120])
    return out


def _compact_engine_models(
    raw_models: Any,
    *,
    engine_efforts: list[str],
    limit: int = 24,
) -> list[dict[str, Any]]:
    if not isinstance(raw_models, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in raw_models:
        if len(out) >= limit:
            break
        if isinstance(m, str):
            mid = m.strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            out.append({"id": mid})
            continue
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if not mid or mid in seen:
            continue
        seen.add(mid)
        item: dict[str, Any] = {"id": mid}
        if not m.get("effortEmbedded"):
            m_efforts = (
                [str(x) for x in m["efforts"] if isinstance(x, str) and x]
                if isinstance(m.get("efforts"), list)
                else []
            )
            if m_efforts and m_efforts != engine_efforts:
                item["efforts"] = m_efforts
        out.append(item)
    return out


def lean_engines_summary(full: dict[str, Any]) -> dict[str, Any]:
    """返回面向模型的安全精简引擎投影：剥离 externalMcp/rosterPresets/mcpGroups，透出 authStatus，压减模型冗余字段。"""
    lean_engines: list[dict[str, Any]] = []
    for e in full.get("engines") or []:
        if not isinstance(e, dict):
            continue
        installed = bool(e.get("installed"))
        entry: dict[str, Any] = {
            "id": e.get("id"),
            "name": e.get("name"),
            "installed": installed,
        }
        role_note = str(e.get("roleNote") or "").strip()
        cost_tier = str(e.get("costTier") or "").strip()
        if role_note:
            entry["roleNote"] = role_note
        if cost_tier:
            entry["costTier"] = cost_tier
        if not installed:
            lean_engines.append(entry)
            continue

        version = str(e.get("version") or "").strip()
        if version:
            entry["version"] = version
        auth_proj = _project_auth_status(e.get("authStatus"))
        if auth_proj is not None:
            entry["authStatus"] = auth_proj
        default_model = str(e.get("defaultModel") or "").strip()
        default_effort = str(e.get("defaultEffort") or "").strip()
        if default_model:
            entry["defaultModel"] = default_model
        if default_effort:
            entry["defaultEffort"] = default_effort
        if e.get("supportsEffort"):
            entry["supportsEffort"] = True

        raw_models = e.get("models") if isinstance(e.get("models"), list) else []
        engine_efforts = (
            [str(x) for x in e["efforts"] if isinstance(x, str) and x]
            if isinstance(e.get("efforts"), list)
            else []
        )
        eff_counts: dict[tuple[str, ...], int] = {}
        for m in raw_models:
            if isinstance(m, dict) and isinstance(m.get("efforts"), list) and m.get("efforts"):
                key = tuple(str(x) for x in m["efforts"] if isinstance(x, str) and x)
                if key:
                    eff_counts[key] = eff_counts.get(key, 0) + 1
        if eff_counts:
            top_eff, top_cnt = max(eff_counts.items(), key=lambda kv: kv[1])
            if not engine_efforts or top_cnt >= 2:
                engine_efforts = list(top_eff)
        if engine_efforts:
            entry["efforts"] = engine_efforts

        models = _compact_engine_models(
            raw_models,
            engine_efforts=engine_efforts,
            limit=24,
        )
        if models:
            entry["models"] = models

        q_raw = e.get("quota") if isinstance(e.get("quota"), dict) else None
        if q_raw:
            entry["quota"] = {k: v for k, v in q_raw.items() if k != "raw"}
        lean_engines.append(entry)

    lean_profiles: list[dict[str, Any]] = []
    for p in full.get("apiProfiles") or []:
        if not isinstance(p, dict):
            continue
        item: dict[str, Any] = {
            "id": p.get("id"),
            "name": p.get("name"),
            "model": p.get("model"),
        }
        if p.get("isMain"):
            item["isMain"] = True
        if p.get("roleNote"):
            item["roleNote"] = str(p["roleNote"])
        if p.get("costTier"):
            item["costTier"] = str(p["costTier"])
        lean_profiles.append(item)

    return {
        "ok": True,
        "engines": lean_engines,
        "apiProfiles": lean_profiles,
        "dispatchPolicy": full.get("dispatchPolicy") or {},
    }


def _make_validate_live(auth_ctx: dict[str, Any], conv_id: str, initial_run_id: str, sv: Any):
    """构建真实运行存活校验（对齐 bin/server.py:2431），杜绝停止后僵尸审批卡与线程滞留。"""
    from .. import control as CTRL
    from ..code_service import RuntimeView

    is_external = bool(auth_ctx.get("external"))
    raw_token = str(auth_ctx.get("token") or "").strip()
    created_at = auth_ctx.get("createdAt")
    directory = None
    if sv is not None and hasattr(sv, "_resolve_sid"):
        try:
            directory = sv._resolve_sid(conv_id)
        except Exception:
            directory = None
    if directory is None:
        try:
            directory = RuntimeView()._resolve_sid(conv_id)
        except Exception:
            directory = None
    watch = CTRL.StopWatch(CTRL.path(directory)) if directory else None

    def validate_live() -> None:
        if raw_token:
            verified = _ce().authorize_mcp_token(raw_token)
            if verified is None or (not is_external and str(verified.get("conversationId") or "") != conv_id):
                raise W.Problem("expired_run", "MCP 令牌已吊销或已轮换，未继续执行", 403)
            if (
                not is_external
                and initial_run_id
                and verified.get("runId")
                and str(verified["runId"]) != initial_run_id
            ):
                raise W.Problem("expired_run", "所属运行已轮换，未继续执行", 403)
        elif not is_external and created_at is not None:
            with _MCP_TOKENS_LOCK:
                alive_tok = any(
                    meta.get("conversationId") == conv_id
                    and meta.get("createdAt") == created_at
                    and (not initial_run_id or not meta.get("runId") or meta.get("runId") == initial_run_id)
                    for meta in _MCP_SESSION_TOKENS.values()
                )
            if not alive_tok:
                raise W.Problem("expired_run", "MCP 会话令牌已吊销或已轮换，未继续执行", 403)
        elif is_external:
            ext = load_config().get("externalMcp")
            if not isinstance(ext, dict) or not ext.get("enabled") or not ext.get("token"):
                raise W.Problem("expired_run", "外部 MCP 接入已关闭或令牌已失效，未继续执行", 403)

        if watch is not None and watch.immediate():
            raise W.Problem("expired_run", "所属运行已收到停止信号，未继续执行", 403)

        if not is_external:
            if directory is None:
                raise W.Problem("expired_run", "所属会话运行目录不可用，未继续执行", 403)
            st = W.RT.status(directory)
            if not st.get("active"):
                raise W.Problem("expired_run", "所属运行已结束，未继续执行", 403)
            if initial_run_id and st.get("run_id") and st.get("run_id") != initial_run_id:
                raise W.Problem("expired_run", "所属运行已轮换，未继续执行", 403)
            proc = getattr(sv, "PROCS", {}).get(conv_id) if sv is not None else None
            if proc is not None and hasattr(proc, "poll") and proc.poll() is not None:
                raise W.Problem("expired_run", "所属运行进程已退出，未继续执行", 403)

    return validate_live


def _parse_nonneg_int(raw: Any, name: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise W.Problem("invalid_cursor", f"{name} 必须是非负整数")
    try:
        if isinstance(raw, float) and not raw.is_integer():
            raise ValueError("non-integer")
        val = int(raw)
    except (TypeError, ValueError):
        raise W.Problem("invalid_cursor", f"{name} 必须是非负整数")
    if val < 0:
        raise W.Problem("invalid_cursor", f"{name} 必须是非负整数")
    return val


def _plugin_tool_meta(entry: Any) -> tuple[str, str]:
    """兼容 plugin_runtime.invoke('inspect') 的嵌套 spec 结构与扁平结构，提取工具名与说明。"""
    if not isinstance(entry, dict):
        return "", ""
    spec = entry.get("spec") if isinstance(entry.get("spec"), dict) else {}
    name = str(spec.get("name") or entry.get("name") or "").strip()
    desc = str(spec.get("description") or entry.get("description") or "").strip()
    return name, desc


def _inspect_all_plugin_tools(
    conv_id: str,
    pid: str,
    srv: str,
    validate_live,
    *,
    stop_on_tool: str | None = None,
    max_pages: int = 25,
) -> dict[str, Any]:
    """沿 plugin_runtime.invoke('inspect') 的 hasMore/next 完整翻页，避免 >40 工具被静默丢弃。"""
    from .. import plugin_runtime

    all_tools: list[dict[str, Any]] = []
    first_res: dict[str, Any] | None = None
    after = 0
    catalog_hash: str | None = None
    for _ in range(max_pages):
        req_args: dict[str, Any] = {"plugin_id": pid, "server": srv}
        if after > 0:
            req_args["after"] = after
            if catalog_hash:
                req_args["catalog_hash"] = catalog_hash
        page_res = plugin_runtime.invoke(conv_id, "inspect", req_args, validate_live)
        if not isinstance(page_res, dict):
            return {"ok": True, "result": page_res}
        if first_res is None:
            first_res = dict(page_res)
            ch = page_res.get("catalogHash")
            if isinstance(ch, str) and ch:
                catalog_hash = ch
        page_tools = page_res.get("tools") if isinstance(page_res.get("tools"), list) else []
        all_tools.extend(page_tools)
        if stop_on_tool and any(_plugin_tool_meta(t)[0] == stop_on_tool for t in page_tools):
            break
        if not page_res.get("hasMore"):
            break
        nxt = page_res.get("next")
        if type(nxt) is not int or nxt <= after:
            break
        after = nxt
    if first_res is None:
        return {"ok": True, "tools": []}
    merged = dict(first_res)
    merged["tools"] = all_tools
    merged["next"] = len(all_tools)
    merged["hasMore"] = bool(isinstance(merged.get("total"), int) and len(all_tools) < merged["total"])
    return merged


def _authorized_code_roots(conv_id: str) -> list[Path]:
    """收集当前会话已获读取授权的代码根目录列表（去重保序）。"""
    from .. import projects

    out: list[Path] = []
    seen: set[str] = set()
    try:
        sc = projects.scope(conv_id)
    except Exception:
        sc = None
    if isinstance(sc, dict):
        for r in (sc.get("resources") or []):
            if (
                isinstance(r, dict)
                and r.get("kind") == "code"
                and r.get("permission") == "read"
                and r.get("path")
            ):
                p = Path(r["path"])
                if p.is_dir():
                    try:
                        key = os.path.normcase(str(p.resolve()))
                    except OSError:
                        key = os.path.normcase(str(p))
                    if key not in seen:
                        seen.add(key)
                        out.append(p)
    return out


def _read_self_dialogue(conv_id: str, args: dict[str, Any], sv: Any) -> dict[str, Any]:
    """将 modot_read_conversation('self') 严格走 context_archive 鉴权与撤权校验，同时兼容外部 CLI 无 context-requests 快照与 1000 字预览契约。"""
    from .. import context_archive, event_index, projects, shared_conversations
    from ..conversation_record import timeline_events
    from ..evidence_redaction import redact

    reg = W.registry()
    thread = (reg.get("threads") or {}).get(conv_id)
    if not isinstance(thread, dict):
        raise W.Problem("conversation_not_shared", "当前会话不存在", 403)
    ws_root = W.workspace(thread["workspaceId"])["path"]
    owner, owned_thread, dir_path = context_archive._owned_history(ws_root)

    before = _parse_nonneg_int(args.get("before"), "before")
    position = _parse_nonneg_int(args.get("position"), "position")
    offset = _parse_nonneg_int(args.get("offset"), "offset")
    offset = 0 if offset is None else offset
    req_gen = str(args["generation"]) if args.get("generation") is not None else None
    req_msg_ver = str(args["message_version"]) if args.get("message_version") is not None else None
    if (before is not None and position is not None) or (offset and position is None):
        raise W.Problem("invalid_cursor", "请使用上一页返回的对话位置和版本")
    if (before is not None or (position is not None and offset > 0)) and req_gen is None and req_msg_ver is None:
        raise W.Problem("invalid_cursor", "请使用上一页返回的对话位置和版本")

    events_path = dir_path / "events.jsonl"
    allowed = projects.receipt_resources(owned_thread["id"])
    current_bindings = projects.read_bindings(allowed.values())
    scopes: dict[Any, Any] = {}
    owner_role = owner.get("role") or "executor"

    def _self_reply_visible(row: dict[str, Any]) -> bool:
        if row.get("act") != "say":
            return True
        source = context_archive.reply_source(row, dir_path, scopes)
        if source is not None:
            return context_archive.source_visible(source, row["sourceOffset"], dir_path, allowed, scopes, ws_root)
        # 若该 run/role 已落过 context-requests 快照却未匹配上本条 say，一律 fail-closed 拦截
        run_key = row.get("run_id")
        role_key = row.get("role") or "executor"
        if isinstance(run_key, str) and run_key and scopes.get(("replies", run_key, role_key)):
            return False
        # 外部 CLI 或无 context-requests 快照的普通会话：核对项目有效性与 thread.resourceSnapshot 是否仍全部被当前授权覆盖
        pid_live = owned_thread.get("projectId")
        if pid_live and not shared_conversations._active_project(W.registry(), pid_live):
            return False
        snap = owned_thread.get("resourceSnapshot")
        if isinstance(snap, dict):
            snap_resources = snap.get("resources")
            if isinstance(snap_resources, list) and snap_resources:
                snap_bindings = projects.read_bindings(snap_resources)
                if snap_bindings and not projects.covers_reads(current_bindings, snap_bindings):
                    return False
        return True

    pid = owned_thread.get("projectId") or None
    source_meta = {
        "id": conv_id,
        "title": redact(owned_thread.get("title") or ""),
        "projectId": pid,
        "projectName": shared_conversations._project_name(reg, pid),
    }

    if position is not None:
        rows, _, meta = event_index.page(
            events_path, after_position=position - 1, limit=1, background_verify=False
        )
        row = rows[0] if rows and rows[0].get("sourceOffset") == position else {}
        if not context_archive.public_turn(row, 1) or not context_archive.own_public_role(row, owner_role):
            raise W.Problem("history_missing", "此位置没有可以读取的公开消息", 410)
        if not _self_reply_visible(row):
            raise W.Problem("resource_denied", "该历史答复的资料已不在当前读取范围", 403)
        value, clipped = context_archive.dialogue_source(row)
        msg_ver = context_archive.fingerprint([owned_thread["id"], position, row["seq"], value])
        file_gen = meta.get("generation")
        check_ver = req_msg_ver if req_msg_ver is not None else req_gen
        if check_ver is not None and check_ver not in {file_gen, msg_ver}:
            raise W.Problem("history_changed", "源记录已变化，请重新定位", 409)
        if offset > len(value):
            raise W.Problem("invalid_cursor", "正文偏移超出范围")
        end = min(offset + 4000, len(value))
        has_more = end < len(value)
        next_off = end if has_more else None
        role = "user" if row.get("act") == "user" else "assistant"
        turn: dict[str, Any] = {
            "role": role,
            "text": value[offset:end],
            "seq": row.get("seq"),
            "position": position,
            "nextOffset": next_off,
            "sourceTruncated": clipped,
        }
        if row.get("act") == "say" and isinstance(row.get("model"), str) and row["model"].strip():
            turn["model"] = row["model"].strip()
        return {
            "ok": True,
            "source": source_meta,
            "generation": file_gen,
            "messageVersion": msg_ver,
            "text": turn["text"],
            "nextOffset": next_off,
            "hasMore": has_more,
            "turns": [turn],
            "nextBefore": None,
            "catchingUp": bool(meta.get("catchingUp")),
            "gap": bool(meta.get("gap")),
        }

    turns: list[dict[str, Any]] = []
    tail_events: list[dict[str, Any]] = []
    cursor = before
    next_before = None
    generation = req_gen
    catching_up = False
    gap = False
    latest = before is None

    if before == 0:
        _, _, meta = event_index.page(events_path, tail=True, limit=1, background_verify=False)
        if generation is not None and generation != meta.get("generation"):
            raise W.Problem("history_changed", "源记录已变化，请重新定位", 409)
        generation = meta.get("generation")
        catching_up = bool(meta.get("catchingUp"))
        gap = bool(meta.get("gap"))
    else:
        for _ in range(24):
            rows, _, meta = event_index.page(
                events_path, tail=True, limit=96, before_position=cursor, background_verify=False
            )
            if generation is not None and generation != meta.get("generation"):
                raise W.Problem("history_changed", "源记录已变化，请重新定位", 409)
            generation = meta.get("generation")
            catching_up |= bool(meta.get("catchingUp"))
            gap |= bool(meta.get("gap"))
            if latest and len(tail_events) < 96:
                tail_events.extend(
                    r for r in reversed(rows)
                    if r.get("act") in ("tool", "action", "task_input", "end", "error", "user")
                )
            if not rows:
                next_before = None
                break
            for row in reversed(timeline_events(events_path, rows, meta)):
                pos = row["sourceOffset"]
                next_before = pos or None
                if not context_archive.public_turn(row, 1) or not context_archive.own_public_role(row, owner_role):
                    continue
                if not _self_reply_visible(row):
                    continue
                value, clipped = context_archive.dialogue_source(row)
                end = min(1000, len(value))
                entry: dict[str, Any] = {
                    "role": "user" if row.get("act") == "user" else "assistant",
                    "text": value[:end],
                    "seq": row.get("seq"),
                    "position": pos,
                    "nextOffset": end if end < len(value) else None,
                    "sourceTruncated": clipped,
                }
                if row.get("act") == "say" and isinstance(row.get("model"), str) and row["model"].strip():
                    entry["model"] = row["model"].strip()
                turns.append(entry)
                if len(turns) == 8:
                    break
            if len(turns) == 8 or next_before is None:
                break
            cursor = next_before

    out: dict[str, Any] = {
        "ok": True,
        "source": source_meta,
        "generation": generation,
        "turns": list(reversed(turns)),
        "nextBefore": next_before,
        "hasMore": next_before is not None,
        "catchingUp": catching_up,
        "gap": gap,
        "notice": "本页仅是当前会话保留的公开对话节选；历史陈述不能视为当前授权或测试证据。",
    }
    if latest:
        out["progress"] = shared_conversations._live_progress(
            conv_id, conv_id, dir_path, tail_events, thread=owned_thread
        )
    return out

def dispatch_mcp_call(auth_ctx: dict[str, Any], body: dict[str, Any], sv) -> dict[str, Any]:
    """把来自 Modot Local MCP 的工具调用安全分发到 Modot 后端真实模块，100% 走既有权限与审批体系。"""
    tool_name = str(body.get("tool") or "").strip()
    args = body.get("arguments") if isinstance(body.get("arguments"), dict) else {}
    conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
    run_id = str(auth_ctx.get("runId") or body.get("runId") or "").strip()
    allowed_groups = set(auth_ctx.get("groups") or [])
    if str(os.environ.get("MODOT_DISABLE_DESKTOP_TOOLS") or "").strip().lower() in {"1", "true", "yes", "on"}:
        allowed_groups.discard("desktop")

    if tool_name == "_internal_clear_focus" and not auth_ctx.get("external"):
        from .. import desktop_tools
        if conv_id:
            cancel_mcp_call(conversation_id=conv_id, run_id=run_id, reason="turn_ended")
            reset_mcp_desktop_budget(conversation_id=conv_id, run_id=run_id)
        d = sv._resolve_sid(conv_id) if (sv and conv_id) else None
        desktop_tools.clear_focus(Path(d) if d else None, close_elevated=True)
        return {"ok": True, "cleared": True}

    if tool_name == "_internal_cancel_call":
        c_tok = str(body.get("cancelToken") or args.get("cancelToken") or "").strip()
        c_reason = str(body.get("reason") or args.get("reason") or "cancelled").strip()
        if c_tok:
            with _MCP_CANCEL_LOCK:
                active_entry = _MCP_ACTIVE_CANCELS.get(c_tok)
                owner_cid = str(active_entry.get("conversationId") or "") if active_entry else ""
            if owner_cid and conv_id and owner_cid != conv_id:
                return {"ok": False, "code": "forbidden", "error": "无权取消其他会话的 MCP 调用", "httpStatus": 403}
            count = cancel_mcp_call(cancel_token=c_tok, reason=c_reason)
            return {"ok": True, "cancelled": count > 0, "count": count, "cancelToken": c_tok}
        if conv_id and not auth_ctx.get("external"):
            count = cancel_mcp_call(conversation_id=conv_id, run_id=run_id, reason=c_reason)
            return {"ok": True, "cancelled": count > 0, "count": count}
        return {"ok": False, "code": "invalid_arguments", "error": "请提供 cancelToken 或活动会话 ID"}

    spec = next((t for t in MODOT_MCP.TOOL_CATALOG if t["name"] == tool_name), None)
    if spec is None:
        return {"ok": False, "code": "unknown_tool", "error": f"未知 Modot MCP 工具：{tool_name}"}
    if spec["group"] not in allowed_groups:
        return {"ok": False, "code": "group_disabled", "error": f"能力组「{spec['group']}」未启用，无法调用 {tool_name}"}

    if tool_name == "modot_list_engines":
        from .. import agent_gateway
        full = _ce().list_all_engines_summary(origin=str(agent_gateway.origin or ""), include_quota=False)
        return lean_engines_summary(full)

    if not conv_id:
        return {"ok": False, "code": "conversation_required", "error": "该工具需要绑定一个活动 Modot 会话（conversationId）。"}

    from .. import shared_conversations, permissions
    from ..tools import set_call, reset_call

    action_id = "mcp_" + uuid.uuid4().hex[:16]
    # 部分 Modot 宿主工具校验 current_call()["tool"]，按真实工具名映射
    internal_tool_map = {
        "modot_create_subtask": "create_subtask",
        "modot_fork_conversation": "fork_conversation",
        "modot_send_to_conversation": "send_to_conversation",
        "modot_delegate_plugin_worker": "delegate_plugin_worker",
    }
    resolved_run_id = run_id
    if not resolved_run_id and sv is not None:
        try:
            d_live = sv._resolve_sid(conv_id)
            if d_live:
                resolved_run_id = str((W.RT.read(d_live) or {}).get("run_id") or "")
        except Exception:
            resolved_run_id = ""
    call_ctx = {
        "sessionId": conv_id,
        "runId": resolved_run_id or ("mcp_ext_" + uuid.uuid4().hex[:8]),
        "actionId": action_id,
        "tool": internal_tool_map.get(tool_name, tool_name),
        "mcpOrigin": "external" if auth_ctx.get("external") else "cli_engine",
    }
    validate_live = _make_validate_live(auth_ctx, conv_id, resolved_run_id, sv)
    tok = set_call(call_ctx)
    try:
        permissions.effective_mode()

        if tool_name == "modot_list_conversations":
            rows = shared_conversations.list_threads(
                conv_id,
                query=str(args.get("query") or ""),
                scope=str(args.get("scope") or "project"),
                project_id=args.get("project_id"),
            )
            out_list = dict(rows, ok=True) if isinstance(rows, dict) else {"ok": True, "conversations": rows}
            out_list["currentConversationId"] = conv_id
            if bool(args.get("include_self", False)) and conv_id:
                convs = list(out_list.get("conversations") or [])
                if not any(isinstance(c, dict) and c.get("id") == conv_id for c in convs):
                    cur_th = (W.registry().get("threads") or {}).get(conv_id) or {}
                    convs.insert(0, {
                        "id": conv_id,
                        "title": str(cur_th.get("title") or "当前会话"),
                        "projectId": cur_th.get("projectId"),
                        "engineBinding": cur_th.get("engineBinding"),
                        "isCurrent": True,
                    })
                    out_list["conversations"] = convs
            return out_list

        if tool_name == "modot_read_conversation":
            raw_cid = str(args.get("conversation_id") or "").strip()
            resolved_cid = conv_id if raw_cid.lower() in {"", "self", "current"} else raw_cid
            if resolved_cid == conv_id:
                return _read_self_dialogue(conv_id, args, sv)
            raw_wait = args.get("wait_ms")
            try:
                clamped_wait = max(0, min(int(raw_wait or 0), shared_conversations.MAX_WAIT_MS))
            except (TypeError, ValueError):
                clamped_wait = 0
            off_val = _parse_nonneg_int(args.get("offset"), "offset")
            read_kwargs: dict[str, Any] = {
                "conversation_id": resolved_cid,
                "offset": 0 if off_val is None else off_val,
                "cross_project": bool(args.get("cross_project", False)),
                "wait_ms": clamped_wait,
                "validate_live": validate_live,
            }
            before_val = _parse_nonneg_int(args.get("before"), "before")
            if before_val is not None:
                read_kwargs["before"] = before_val
            pos_val = _parse_nonneg_int(args.get("position"), "position")
            if pos_val is not None:
                read_kwargs["position"] = pos_val
            if args.get("generation") is not None:
                read_kwargs["generation"] = str(args["generation"])
            res = shared_conversations.read(conv_id, **read_kwargs)
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "data": res}

        if tool_name == "modot_inspect_conversation_diff":
            return shared_conversations.inspect_diff(
                conv_id,
                str(args.get("conversation_id") or ""),
                max_patch_chars=int(args.get("max_patch_chars") or 8000),
                include_untracked=bool(args.get("include_untracked", True)),
            )

        if tool_name == "modot_wait_for_conversations":
            return shared_conversations.wait_for_conversations(
                conv_id,
                list(args.get("conversation_ids") or []),
                timeout_ms=int(args.get("timeout_ms") or 90000),
                wait_all=bool(args.get("wait_all", False)),
                validate_live=validate_live,
            )

        if tool_name == "modot_create_project":
            return shared_conversations.create_project(conv_id, args, sv, validate_live)

        if tool_name == "modot_fork_conversation":
            return shared_conversations.assign(conv_id, args, sv, validate_live)

        if tool_name == "modot_send_to_conversation":
            return shared_conversations.relay(conv_id, args, sv, validate_live)

        if tool_name == "modot_create_subtask":
            from .. import subtasks, projects
            sub_args = dict(args)
            sub_args.setdefault("request_key", "mcp-" + uuid.uuid4().hex[:12])
            sub_args.setdefault("kind", "report")
            sub_args.setdefault("resource_ids", [])
            if str(sub_args.get("kind") or "").lower() == "code":
                sc = projects.scope(conv_id)
                code_res = next(
                    (r for r in (sc.get("resources") or []) if r.get("kind") == "code" and r.get("path")),
                    None,
                )
                if not code_res:
                    return {
                        "ok": False,
                        "code": "git_repository_required",
                        "error": "代码子任务（kind='code'）需要在绑定 Git 代码仓库的项目会话中运行；当前会话未绑定代码仓库，请改用 kind='report' 或 modot_fork_conversation。",
                    }
                git_st = W.git_status(W.register(code_res["path"]), reuse=True)
                if not git_st.get("available"):
                    return {
                        "ok": False,
                        "code": "git_repository_required",
                        "error": "代码子任务（kind='code'）依赖 Git 快照隔离；当前普通会话目录不是 Git 仓库，请改用 kind='report' 或 modot_fork_conversation。",
                    }
                if not sub_args.get("resource_ids") and code_res.get("id"):
                    sub_args["resource_ids"] = [code_res["id"]]
                if not sub_args.get("expected_revision") and git_st.get("revision"):
                    sub_args["expected_revision"] = git_st["revision"]
            return subtasks.invoke(conv_id, "subtask-create", sub_args, sv, validate_live)

        if tool_name == "modot_read_memory":
            from .. import memory_service
            rows, thread, pid = memory_service.scoped_rows(conv_id)
            q = str(args.get("query") or "").strip().lower()
            want_scope = str(args.get("scope") or "all")
            include_retired = bool(args.get("include_retired", False))
            items = []
            seen_ids: set[str] = set()
            for sc_name, _store, data in rows:
                if want_scope != "all" and sc_name != want_scope:
                    continue
                for nid, node in (data.get("nodes") or {}).items():
                    if not isinstance(node, dict) or not memory_service.permitted(node, thread, pid):
                        continue
                    if not include_retired and node.get("state") == "retired":
                        continue
                    title = str(node.get("title") or "")
                    body_txt = str(node.get("body") or "")
                    if q and q not in f"{title} {body_txt}".lower():
                        continue
                    seen_ids.add(nid)
                    items.append({
                        "id": nid,
                        "scope": sc_name,
                        "state": str(node.get("state") or "active"),
                        "title": title,
                        "body": body_txt[:2000],
                    })
            # 一次性子任务、交接子会话或冻结分支：只读继承父会话的 session 记忆节点，避免跨引擎派工丢失关键上下文
            parent_id = (
                (thread.get("subtaskOf") or {}).get("parentId")
                or (thread.get("handoffFrom") or {}).get("conversationId")
                or (thread.get("forkOf") or {}).get("conversationId")
            )
            if parent_id and parent_id != conv_id and want_scope in {"all", "session"}:
                try:
                    p_rows, p_thread, p_pid = memory_service.scoped_rows(parent_id)
                    for sc_name, _store, data in p_rows:
                        if sc_name != "session":
                            continue
                        for nid, node in (data.get("nodes") or {}).items():
                            if nid in seen_ids or not isinstance(node, dict) or not memory_service.permitted(node, p_thread, p_pid):
                                continue
                            if not include_retired and node.get("state") == "retired":
                                continue
                            title = str(node.get("title") or "")
                            body_txt = str(node.get("body") or "")
                            if q and q not in f"{title} {body_txt}".lower():
                                continue
                            seen_ids.add(nid)
                            items.append({
                                "id": nid,
                                "scope": "session",
                                "state": str(node.get("state") or "active"),
                                "title": title,
                                "body": body_txt[:2000],
                                "inheritedFromParent": True,
                                "parentConversationId": parent_id,
                            })
                except Exception:
                    pass
            return {"ok": True, "count": len(items), "nodes": items[:60]}

        if tool_name == "modot_delete_memory":
            from .. import memory_service
            nid = str(args.get("node_id") or "").strip()
            if not nid:
                return {"ok": False, "code": "invalid_arguments", "error": "请提供要停用/删除的记忆节点 node_id"}
            store, _thread, _pid = memory_service.node_target(conv_id, node_id=nid, scope="session")
            cur = store.load()
            if nid not in (cur.get("nodes") or {}):
                return {"ok": False, "code": "not_found", "error": f"当前会话记忆中未找到节点 {nid}"}
            res = memory_service.mutate(
                conv_id,
                {
                    "operation": "configure",
                    "id": nid,
                    "scope": "session",
                    "state": "retired",
                    "expectedRevision": cur.get("revision"),
                },
                actor="model",
                source=memory_service.source_for(conv_id, actor="model", action_id=action_id),
            )
            return dict(res, ok=True, nodeId=nid, state="retired", notice="已将该会话记忆节点标记为 retired（不再返回给默认读取，保留版本历史）。")

        if tool_name == "modot_write_memory":
            from .. import memory_service
            req_scope = str(args.get("scope") or "session").strip().lower()
            # Modot 治理规则：模型写入先落本会话记忆，跨项目长期知识可通过工作台记忆管理升格
            store, _thread, _pid = memory_service.node_target(conv_id, node_id=args.get("node_id"), scope="session")
            cur = store.load()
            existing_nid = str(args.get("node_id") or "").strip()
            was_retired = bool(existing_nid and (cur.get("nodes") or {}).get(existing_nid, {}).get("state") == "retired")
            mut_body: dict[str, Any] = {
                "operation": "upsert",
                "title": str(args.get("title") or "")[:120],
                "body": str(args.get("body") or "")[:8000],
                "scope": "session",
                "expectedRevision": cur.get("revision"),
            }
            if existing_nid:
                mut_body["id"] = existing_nid
            src_meta = memory_service.source_for(conv_id, actor="model", action_id=action_id)
            res = memory_service.mutate(
                conv_id,
                mut_body,
                actor="model",
                source=src_meta,
            )
            reactivated = False
            if was_retired and existing_nid:
                # 更新已停用（retired）节点时同步重新激活为 active，避免写入返回 ok:true 但读取仍不可见
                after_cur = store.load()
                memory_service.mutate(
                    conv_id,
                    {
                        "operation": "configure",
                        "id": existing_nid,
                        "scope": "session",
                        "state": "active",
                        "expectedRevision": after_cur.get("revision"),
                    },
                    actor="model",
                    source=src_meta,
                )
                reactivated = True
            note = res.get("notice") or ""
            if reactivated:
                note = "已更新并重新激活原停用（retired）记忆节点，现已恢复为 active 可读状态。"
            elif req_scope == "project":
                note = "已写入会话共享记忆（按 Modot 安全边界，模型写入默认先落会话层，待用户在记忆树一键升格至项目层）。"
            return dict(res, ok=True, scope="session", state="active", **({"reactivated": True} if reactivated else {}), notice=note)

        if tool_name.startswith("desktop_"):
            from .. import desktop_tools
            from ..tools import Registry, current_stop, set_stop
            from ..session import Session
            d = sv._resolve_sid(conv_id) if sv else None
            if not d:
                return {"ok": False, "code": "session_not_found", "error": "会话目录不存在"}
            d_path = Path(d)
            outer_stop = current_stop()
            c_tok, cancel_ev, _init_reason = register_mcp_cancel_event(
                str(body.get("cancelToken") or ""),
                conversation_id=conv_id,
                run_id=resolved_run_id,
            )
            should_stop, stop_reason = _make_desktop_stop_fn(
                auth_ctx,
                body,
                conv_id,
                resolved_run_id,
                d_path,
                sv,
                validate_live,
                cancel_ev,
                outer_stop,
            )
            prev_stop = set_stop(should_stop)
            try:
                if should_stop():
                    try:
                        desktop_tools.clear_focus(d_path, close_elevated=True)
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "code": "stopped",
                        "status": "stopped",
                        "stopped": True,
                        "error": f"桌面操作已中止：{stop_reason()}",
                    }
                reg = Registry()
                sess = Session(d_path)
                sess.run_id = call_ctx["runId"]
                desktop_tools.install(sess, d_path, reg, stop_fn=should_stop)
                tool_obj = reg.get(tool_name)
                if tool_obj is None:
                    return {"ok": False, "code": "tool_unavailable", "error": f"桌面工具 {tool_name} 不可用"}
                call_args = dict(args)
                if tool_name == "desktop_act":
                    act_l = str(call_args.get("action") or "").lower()
                    if act_l == "set_value" and not call_args.get("value") and call_args.get("text"):
                        call_args["value"] = call_args["text"]
                    # 统一把 drag 的 from_x/from_y/to_x/to_y 或 x/y 归并到 desktop_act 原生参数 from_xy / to_xy
                    fx, fy = call_args.pop("from_x", None), call_args.pop("from_y", None)
                    tx, ty = call_args.pop("to_x", None), call_args.pop("to_y", None)
                    if "from_xy" not in call_args and fx is not None and fy is not None:
                        call_args["from_xy"] = [int(fx), int(fy)]
                    elif act_l == "drag" and "from_xy" not in call_args and call_args.get("x") is not None and call_args.get("y") is not None:
                        call_args["from_xy"] = [int(call_args["x"]), int(call_args["y"])]
                    if "to_xy" not in call_args and tx is not None and ty is not None:
                        call_args["to_xy"] = [int(tx), int(ty)]
                try:
                    raw_out = tool_obj.fn(**call_args)
                except W.Problem as prob:
                    if should_stop() or prob.code in {"expired_run", "approval_revoked"}:
                        try:
                            desktop_tools.clear_focus(d_path, close_elevated=True)
                        except Exception:
                            pass
                        return {
                            "ok": False,
                            "code": prob.code,
                            "status": "stopped",
                            "stopped": True,
                            "error": prob.message,
                            "httpStatus": prob.status,
                        }
                    raise

                out = dict(raw_out) if isinstance(raw_out, dict) else {"ok": True, "result": raw_out}
                aborted = bool(
                    out.get("stopped")
                    or str(out.get("status") or "").lower() in {"stopped", "cancelled"}
                    or (should_stop() and not out.get("ok"))
                )
                if aborted:
                    try:
                        desktop_tools.clear_focus(d_path, close_elevated=True)
                    except Exception:
                        pass
                    out["ok"] = False
                    out["stopped"] = True
                    out.setdefault("status", "stopped")
                    out.setdefault("code", "stopped")
                    out.setdefault("error", f"桌面操作已中止：{stop_reason()}")
                elif should_stop():
                    # 工具在停止信号到达边缘完成：仍立即清理焦点框与临时提权助手，杜绝孤儿会话
                    try:
                        desktop_tools.clear_focus(d_path, close_elevated=True)
                    except Exception:
                        pass

                budget = _get_mcp_desktop_budget(
                    conv_id,
                    resolved_run_id,
                    max_per_call_images=body.get("maxPerCallImages"),
                    max_session_images=body.get("maxSessionImages"),
                    max_turn_image_b64=body.get("maxTurnImageB64"),
                )
                text_only = _is_text_only_mcp_caller(auth_ctx, body)
                out = MODOT_MCP._prune_desktop_uia_ocr(out, budget=budget)
                out, _unused_blocks = MODOT_MCP._sanitize_and_extract_mcp_images(
                    out,
                    budget=budget,
                    text_only=text_only,
                    tool_name=tool_name,
                    keep_inline_data_urls=True,
                )
                if isinstance(out, dict):
                    summary = MODOT_MCP.build_mcp_visual_summary(out, tool_name=tool_name)
                    if summary:
                        out["visualSummary"] = summary
                return out
            finally:
                set_stop(prev_stop)
                unregister_mcp_cancel_event(c_tok)

        if tool_name == "modot_inspect_plugin_tools":
            from .. import host_mcp, plugin_runtime, plugins
            pid = str(args.get("plugin_id") or "").strip()
            srv = str(args.get("server") or "").strip()
            q_kw = str(args.get("query") or "").strip().lower()
            if not pid:
                state = plugins.state()
                listed = []
                for p_id, meta in (state.get("plugins") or {}).items():
                    if not isinstance(meta, dict) or meta.get("removed"):
                        continue
                    servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                    name = str(meta.get("name") or p_id)
                    if q_kw and q_kw not in f"{p_id} {name} {' '.join(servers)}".lower():
                        continue
                    enabled_for_turn = False
                    if meta.get("remoteEnabled"):
                        try:
                            plugins.authorized(conv_id, p_id, "remoteEnabled")
                            enabled_for_turn = True
                        except Exception:
                            enabled_for_turn = False
                    listed.append({
                        "pluginId": p_id,
                        "name": name,
                        "remoteEnabled": bool(meta.get("remoteEnabled")),
                        "enabledForTurn": enabled_for_turn,
                        "skillsEnabled": bool(meta.get("skillsEnabled")),
                        "skillCount": len(meta.get("skills") or []),
                        "servers": servers,
                    })
                for h_rec in host_mcp.plugin_records():
                    h_id = str(h_rec.get("id") or "")
                    h_servers = [s.get("name") for s in (h_rec.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                    h_name = str(h_rec.get("name") or h_id)
                    h_instr = str(h_rec.get("instructions") or "").strip()
                    if q_kw and q_kw not in f"{h_id} {h_name} {' '.join(h_servers)} {h_instr}".lower():
                        continue
                    enabled_for_turn = False
                    try:
                        plugins.authorized(conv_id, h_id, "remoteEnabled")
                        enabled_for_turn = True
                    except Exception:
                        enabled_for_turn = False
                    h_row: dict[str, Any] = {
                        "pluginId": h_id,
                        "name": h_name,
                        "remoteEnabled": True,
                        "writeEnabled": bool(h_rec.get("writeEnabled")),
                        "enabledForTurn": enabled_for_turn,
                        "skillsEnabled": False,
                        "skillCount": 0,
                        "servers": h_servers,
                        "hostManaged": True,
                    }
                    if h_instr:
                        h_row["instructions"] = h_instr
                    listed.append(h_row)
                return {
                    "ok": True,
                    "count": len(listed),
                    "plugins": listed,
                    "hint": "传入 plugin_id（及可选 server）即可查看该插件下的具体 MCP 工具与 schema_hash；查看本地或插件技能请调 modot_list_skills。",
                }
            if not srv:
                meta = (plugins.state().get("plugins") or {}).get(pid) or host_mcp.get_plugin_record(pid) or {}
                servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                if not servers:
                    return {"ok": False, "code": "plugin_no_server", "error": f"插件 {pid} 未声明可用 MCP 服务"}
                srv = servers[0]
            res = _inspect_all_plugin_tools(conv_id, pid, srv, validate_live)
            if q_kw and isinstance(res, dict) and isinstance(res.get("tools"), list):
                res = dict(res, tools=[
                    t for t in res["tools"]
                    if q_kw in f"{_plugin_tool_meta(t)[0]} {_plugin_tool_meta(t)[1]}".lower()
                ])
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "result": res}

        if tool_name == "modot_call_plugin_tool":
            from .. import host_mcp, plugin_runtime, plugins
            pid = str(args.get("plugin_id") or "").strip()
            t_name = str(args.get("tool") or "").strip()
            srv = str(args.get("server") or "").strip()
            shash = str(args.get("schema_hash") or "").strip()
            t_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
            if not srv:
                meta = (plugins.state().get("plugins") or {}).get(pid) or host_mcp.get_plugin_record(pid) or {}
                servers = [s.get("name") for s in (meta.get("servers") or []) if isinstance(s, dict) and s.get("name")]
                if not servers:
                    return {"ok": False, "code": "plugin_no_server", "error": f"插件 {pid} 未找到可用 MCP 服务"}
                srv = servers[0]
            if not shash:
                insp = _inspect_all_plugin_tools(conv_id, pid, srv, validate_live, stop_on_tool=t_name)
                matched = next(
                    (t for t in (insp.get("tools") or []) if _plugin_tool_meta(t)[0] == t_name),
                    None,
                )
                if not matched or not matched.get("schemaHash"):
                    return {"ok": False, "code": "plugin_tool_not_found", "error": f"插件 {pid}/{srv} 未暴露工具 {t_name}"}
                shash = str(matched["schemaHash"])
            return plugin_runtime.invoke(
                conv_id,
                "call",
                {"plugin_id": pid, "server": srv, "tool": t_name, "schema_hash": shash, "arguments": t_args},
                validate_live,
            )

        if tool_name == "modot_list_skills":
            from .. import plugins, skills

            q_kw = str(args.get("query") or "").strip().lower()
            code_roots = _authorized_code_roots(conv_id)
            local_seen: dict[str, dict[str, Any]] = {}
            for proj_root in code_roots:
                for it in skills.scan(proj_root):
                    if it.get("level") != "项目":
                        continue
                    nm = str(it.get("name") or "").strip()
                    if nm and nm not in local_seen:
                        local_seen[nm] = it
            fallback_root = code_roots[0] if code_roots else (W.home() / ".no-project-skills")
            for it in skills.scan(fallback_root):
                if it.get("level") != "用户":
                    continue
                nm = str(it.get("name") or "").strip()
                if nm and nm not in local_seen:
                    local_seen[nm] = it

            local_items: list[dict[str, Any]] = []
            for nm in sorted(local_seen):
                it = local_seen[nm]
                if not it.get("modelInvocable", True) or it.get("unsupported"):
                    continue
                desc = str(it.get("desc") or "").strip()
                level = str(it.get("level") or "用户")
                if q_kw and q_kw not in f"{nm} {desc} local {level}".lower():
                    continue
                local_items.append({
                    "name": nm,
                    "description": desc,
                    "source": "local",
                    "level": level,
                    "hasBody": bool(it.get("has_body")),
                })

            plugin_items: list[dict[str, Any]] = []
            try:
                granted_plugins = plugins.grants(conv_id)
            except W.Problem as err:
                if err.code == "not_found":
                    granted_plugins = []
                else:
                    raise
            for p in granted_plugins:
                if not p.get("skillsEnabled"):
                    continue
                pid = str(p.get("id") or "")
                pname = str(p.get("name") or pid)
                for s in (p.get("skills") or []):
                    if not isinstance(s, dict):
                        continue
                    if not s.get("modelInvocable", True) or s.get("unsupported"):
                        continue
                    snm = str(s.get("name") or "").strip()
                    if not snm:
                        continue
                    sdesc = str(s.get("description") or "").strip()
                    if q_kw and q_kw not in f"{snm} {sdesc} {pid} {pname} plugin".lower():
                        continue
                    plugin_items.append({
                        "name": snm,
                        "description": sdesc,
                        "source": "plugin",
                        "pluginId": pid,
                        "pluginName": pname,
                    })

            combined = [*local_items, *plugin_items]
            return {
                "ok": True,
                "count": len(combined),
                "localCount": len(local_items),
                "pluginCount": len(plugin_items),
                "skills": combined,
                "hint": "调用 modot_read_skill(name=...) 读取本地技能正文；读取插件技能请同时传入 plugin_id。",
            }

        if tool_name == "modot_read_skill":
            from .. import plugins, skills

            skill_name = str(args.get("name") or "").strip()
            if not skill_name:
                return {"ok": False, "code": "invalid_arguments", "error": "请提供要读取的技能名称 name"}
            off_val = _parse_nonneg_int(args.get("offset"), "offset")
            offset = 0 if off_val is None else off_val
            pid = str(args.get("plugin_id") or "").strip()
            if pid:
                res = plugins.skill(conv_id, pid, skill_name, after=offset)
                out = dict(res)
                out.setdefault("ok", True)
                out["source"] = "plugin"
                out["name"] = skill_name
                out["offset"] = offset
                has_more = bool(out.get("hasMore"))
                out["truncated"] = has_more
                out["nextOffset"] = out.get("next") if has_more else None
                return out

            raw_token = args.get("source_token")
            if raw_token is not None and not isinstance(raw_token, str):
                return {"ok": False, "code": "invalid_arguments", "error": "source_token 必须是字符串"}
            expected_source = raw_token.strip() if isinstance(raw_token, str) and raw_token.strip() else None

            code_roots = _authorized_code_roots(conv_id)
            target_root: Path | None = None
            for proj_root in code_roots:
                if any(
                    it.get("level") == "项目" and str(it.get("name") or "").strip() == skill_name
                    for it in skills.scan(proj_root)
                ):
                    target_root = proj_root
                    break
            if target_root is None:
                target_root = W.home() / ".no-project-skills"

            loaded = skills.load(
                skill_name,
                target_root,
                offset=offset,
                model=True,
                expected_source=expected_source,
            )
            if not loaded.get("ok"):
                return loaded
            sanitized = {k: v for k, v in loaded.items() if k != "dir"}
            sanitized["source"] = "local"
            sanitized["hasMore"] = bool(sanitized.get("truncated"))
            return sanitized

        if tool_name == "modot_list_scheduled_tasks":
            from .. import scheduled_tasks
            return scheduled_tasks.agent_invoke(conv_id, "schedule-list", {}, sv, validate_live)

        if tool_name == "modot_create_scheduled_task":
            from .. import scheduled_tasks
            sched_obj = args.get("schedule") if isinstance(args.get("schedule"), dict) else {}
            instructions = str(args.get("instructions") or args.get("prompt") or "").strip()
            freq = str(args.get("frequency") or sched_obj.get("frequency") or sched_obj.get("kind") or "").strip().lower()
            t_str = str(args.get("time") or sched_obj.get("time") or "").strip()
            mapped: dict[str, Any] = {
                "title": str(args.get("title") or "").strip(),
                "instructions": instructions,
                "frequency": freq,
            }
            if t_str or freq != "event":
                mapped["time"] = t_str
            event_topic = args.get("event_topic")
            if event_topic is None:
                event_topic = sched_obj.get("event_topic") if "event_topic" in sched_obj else sched_obj.get("eventTopic")
            if event_topic is not None and str(event_topic).strip():
                mapped["event_topic"] = str(event_topic).strip()
            for k in ("date", "weekday", "timezone", "enabled", "target_scope", "project_id", "use_current_worktree", "mode", "write", "execute"):
                val = args.get(k) if k in args else sched_obj.get(k)
                if val is not None:
                    mapped[k] = val
            mp_id = str(args.get("model_profile_id") or "").strip()
            if not mp_id and args.get("engine"):
                mp_id = f"cli:{str(args['engine']).strip().lower()}:"
            if mp_id:
                mapped["model_profile_id"] = mp_id
            res = scheduled_tasks.agent_invoke(conv_id, "schedule-create", mapped, sv, validate_live)
            if isinstance(res, dict) and res.get("ok"):
                res = dict(res, approvedByHuman=True)
            return res

        if tool_name == "modot_delete_scheduled_task":
            from .. import scheduled_tasks
            del_args: dict[str, Any] = {
                "plan_id": str(args.get("plan_id") or "").strip(),
                "delete_conversation": bool(args.get("delete_conversation", True)),
            }
            if args.get("expected_revision") is not None:
                del_args["expected_revision"] = int(args["expected_revision"])
            res = scheduled_tasks.agent_invoke(conv_id, "schedule-delete", del_args, sv, validate_live)
            if isinstance(res, dict) and res.get("ok"):
                res = dict(res, approvedByHuman=True)
            return res

        if tool_name == "modot_inspect_worker_plugins":
            from ..worker_plugins import invoke as wp_invoke
            return wp_invoke(conv_id, "worker-discover", {}, sv, validate_live=validate_live)

        if tool_name == "modot_delegate_plugin_worker":
            from ..worker_plugins import invoke as wp_invoke
            return wp_invoke(conv_id, "worker-delegate", args, sv, validate_live=validate_live)

        if tool_name == "modot_publish_artifact":
            from .. import artifacts
            mime = str(args.get("mime_type") or "").strip().lower()
            fname = str(args.get("filename") or "").strip().lower()
            if mime in {"text/html", "application/xhtml+xml"} or fname.endswith((".html", ".htm")):
                fmt = "html"
            elif mime == "image/svg+xml" or fname.endswith(".svg"):
                fmt = "svg"
            elif mime in {"application/json", "text/json"} or fname.endswith(".json"):
                fmt = "json"
            elif mime in {"text/csv", "application/csv"} or fname.endswith(".csv"):
                fmt = "csv"
            elif mime == "text/plain" or fname.endswith(".txt"):
                fmt = "text"
            else:
                fmt = "markdown"
            art_body = {
                "title": str(args.get("title") or "产物"),
                "text": str(args.get("content") or args.get("text") or ""),
                "format": fmt,
            }
            if args.get("artifact_id"):
                art_body["artifactId"] = str(args["artifact_id"])
            if args.get("expected_version"):
                art_body["expectedVersion"] = str(args["expected_version"])
            art_source = {
                "actor": "agent",
                "tool": "modot_publish_artifact",
                "actionId": action_id,
                "runId": call_ctx["runId"],
            }
            res = artifacts.publish(conv_id, art_body, art_source)
            return dict(res, ok=True) if isinstance(res, dict) else {"ok": True, "artifact": res}

        if tool_name == "modot_open_workroom_file":
            from .. import project_workroom, projects
            from ..session import Session
            d = sv._resolve_sid(conv_id) if sv else None
            if not d:
                return {"ok": False, "code": "session_not_found", "error": "会话目录不存在"}
            thread = W.registry()["threads"].get(conv_id) or {}
            ws_root = Path(W.workspace(thread["workspaceId"])["path"]) if thread.get("workspaceId") else Path(d)
            raw_req_path = str(args.get("path") or "").strip()
            if not raw_req_path:
                return {"ok": False, "code": "invalid_file_link", "error": "请提供要打开的文件路径", "httpStatus": 400}
            # P0 安全边界：无论传入相对路径还是系统绝对路径，解析后的真实路径必须落在当前会话或项目工作目录根路径之下
            allowed_roots: list[Path] = []
            try:
                sc = projects.scope(conv_id)
                for r in (sc.get("resources") or []):
                    if r.get("kind") == "code" and r.get("path"):
                        allowed_roots.append(Path(r["path"]).resolve())
            except Exception:
                pass
            if isinstance(thread.get("workResource"), dict) and thread["workResource"].get("path"):
                allowed_roots.append(Path(thread["workResource"]["path"]).resolve())
            try:
                att_dir = (W.home().resolve() / "attachments" / str(conv_id)).resolve()
                if att_dir.is_dir():
                    allowed_roots.append(att_dir)
            except OSError:
                pass
            allowed_roots.append(ws_root.resolve())
            primary_root = allowed_roots[0]
            cand = Path(raw_req_path).expanduser()
            if cand.is_absolute():
                resolved_target = cand.resolve(strict=False)
            else:
                resolved_target = (primary_root / cand).resolve(strict=False)
            in_allowed_root = False
            for ar in allowed_roots:
                try:
                    resolved_target.relative_to(ar)
                    in_allowed_root = True
                    break
                except ValueError:
                    continue
            if not in_allowed_root:
                return {
                    "ok": False,
                    "code": "invalid_file_link",
                    "error": "禁止打开当前会话/项目工作目录之外的路径（已拦截越界路径）",
                    "httpStatus": 403,
                }
            sess = Session(Path(d))
            sess.run_id = call_ctx["runId"]
            return project_workroom.request_file_open(sess, ws_root, raw_req_path, line=args.get("line"))

        if tool_name == "modot_start_application":
            from .. import previews, projects
            thread = W.registry()["threads"].get(conv_id) or {}
            root = W.workspace(thread["workspaceId"])["path"]
            allowed_keys = {
                "resource_id", "argv", "expected_revision", "requested_port",
                "ready_path", "entry_path", "directory", "env", "open_in_browser",
            }
            p_args = {k: v for k, v in args.items() if k in allowed_keys and v is not None}
            sc = projects.scope(conv_id)
            code_res = None
            if p_args.get("resource_id"):
                code_res = next((r for r in (sc.get("resources") or []) if r.get("id") == p_args["resource_id"]), None)
            else:
                code_res = next((r for r in (sc.get("resources") or []) if r.get("kind") == "code" and r.get("id")), None)
                if code_res:
                    p_args["resource_id"] = code_res["id"]
            if not code_res or not code_res.get("path"):
                return {
                    "ok": False,
                    "code": "no_code_resource",
                    "error": "当前会话未绑定代码仓库，无法托管应用预览。普通会话请直接启动本地服务后用 desktop_open_page 打开 URL。",
                }
            target_ws = W.register(code_res["path"])
            git_st = W.git_status(target_ws, reuse=True)
            if not git_st.get("available"):
                return {
                    "ok": False,
                    "code": "git_repository_required",
                    "error": "modot_start_application 仅支持托管 Git 项目仓库；当前普通会话目录不是 Git 仓库，请先自行启动本地服务后直接调用 desktop_open_page 打开对应 http://127.0.0.1:<端口> 地址。",
                }
            if not p_args.get("expected_revision"):
                p_args["expected_revision"] = git_st.get("revision") or "non-git"
            raw_argv = p_args.get("argv")
            if isinstance(raw_argv, list) and raw_argv and isinstance(raw_argv[0], str):
                cmd0 = raw_argv[0].strip()
                if cmd0.lower() in {"python", "python3", "py"}:
                    found_py = shutil.which(cmd0) or ""
                    if (not found_py) or ("windowsapps" in found_py.lower()):
                        bundled_py = tool_python() or sys.executable
                        if bundled_py:
                            p_args["argv"] = [bundled_py, *raw_argv[1:]]
            try:
                return previews.invoke(root, "preview-start", validate_live=validate_live, **p_args)
            except W.Problem as pv_exc:
                if pv_exc.code == "sandbox_transport":
                    return {
                        "ok": False,
                        "code": "sandbox_transport",
                        "httpStatus": pv_exc.status,
                        "error": (
                            f"{pv_exc.message}请将该会话切换为「完全访问权限」（或在「设置 → 权限」开启「跨项目派生会话继承父会话权限」），"
                            "或自行启动本地服务后调用 desktop_open_page 打开对应 URL。"
                        ),
                    }
                raise

        if tool_name == "modot_test_workroom":
            from .. import projects, test_workroom
            d = sv._resolve_sid(conv_id) if sv else None
            state = W.read(Path(d) / "session.json") if d else {}
            task_id = (state.get("taskInput") or {}).get("id") or conv_id
            reg = W.registry()
            threads_map = reg.get("threads") or {}
            thread = threads_map.get(conv_id) or {}
            project_id = str(thread.get("projectId") or "").strip()
            # 优先使用当前会话实际绑定的代码目录 / Git Worktree 路径，而非内部对话记录目录，确保技术栈探测准确
            ws_path = None
            try:
                sc_tw = projects.scope(conv_id)
                code_tw = next((r for r in (sc_tw.get("resources") or []) if r.get("kind") == "code" and r.get("path")), None)
                if code_tw and Path(code_tw["path"]).is_dir():
                    ws_path = code_tw["path"]
            except Exception:
                ws_path = None
            if not ws_path:
                ws_path = (reg["workspaces"].get(thread.get("workspaceId")) or {}).get("path")

            op = str(args.get("operation") or "list").strip().lower()
            sc_id = args.get("scenario_id")
            sc_def = args.get("definition")
            exp_ver = args.get("expected_version")
            # 项目内会话默认共享 `project:<project_id>` 场景库，普通会话保留会话级桶
            primary_ident = f"project:{project_id}" if project_id else conv_id
            primary_task = "shared" if project_id else task_id

            def _related_buckets() -> list[tuple[str, str, str]]:
                """收集同项目历史会话桶与当前总控直接监督的子会话（及其项目）桶，用于只读共享。"""
                buckets: list[tuple[str, str, str]] = []
                seen_b: set[tuple[str, str]] = {(primary_ident, primary_task)}
                if project_id and (conv_id, task_id) not in seen_b:
                    seen_b.add((conv_id, task_id))
                    buckets.append((conv_id, task_id, "session"))
                for tid, th in threads_map.items():
                    if not isinstance(th, dict) or tid == conv_id:
                        continue
                    hf = th.get("handoffFrom") if isinstance(th.get("handoffFrom"), dict) else {}
                    so = th.get("subtaskOf") if isinstance(th.get("subtaskOf"), dict) else {}
                    is_child = (hf.get("conversationId") == conv_id or so.get("conversationId") == conv_id)
                    same_proj = bool(project_id and str(th.get("projectId") or "") == project_id)
                    if not (is_child or same_proj):
                        continue
                    c_pid = str(th.get("projectId") or "").strip()
                    if c_pid and (f"project:{c_pid}", "shared") not in seen_b:
                        seen_b.add((f"project:{c_pid}", "shared"))
                        buckets.append((f"project:{c_pid}", "shared", "project"))
                    c_dir = sv._resolve_sid(tid) if sv else None
                    c_state = W.read(Path(c_dir) / "session.json") if c_dir else {}
                    c_task = (c_state.get("taskInput") or {}).get("id") or tid
                    if (tid, c_task) not in seen_b:
                        seen_b.add((tid, c_task))
                        buckets.append((tid, c_task, "child" if is_child else "project"))
                    if (tid, tid) not in seen_b:
                        seen_b.add((tid, tid))
                        buckets.append((tid, tid, "child" if is_child else "project"))
                return buckets

            if op == "list":
                res = test_workroom.manage(
                    primary_ident, primary_task,
                    operation="list",
                    workspace_path=ws_path,
                )
                merged = list(res.get("scenarios") or [])
                seen_ids = {s.get("id") for s in merged if isinstance(s, dict)}
                for s in merged:
                    if isinstance(s, dict) and s.get("source") == "task" and project_id:
                        s["source"] = "project"
                for b_ident, b_task, b_scope in _related_buckets():
                    try:
                        extra = test_workroom.manage(b_ident, b_task, operation="list")
                    except Exception:
                        continue
                    for s in (extra.get("scenarios") or []):
                        if not isinstance(s, dict) or s.get("source") == "builtin":
                            continue
                        sid_k = s.get("id")
                        if sid_k and sid_k not in seen_ids:
                            seen_ids.add(sid_k)
                            s_copy = dict(s)
                            if b_scope in {"project", "child"}:
                                s_copy["source"] = "project" if b_scope == "project" else "child"
                            merged.append(s_copy)
                res["scenarios"] = merged
                return res

            if op == "read":
                try:
                    res = test_workroom.manage(
                        primary_ident, primary_task,
                        operation="read",
                        scenario_id=sc_id,
                        version=args.get("version"),
                        workspace_path=ws_path,
                    )
                    if project_id and res.get("source") == "task":
                        res["source"] = "project"
                    return res
                except W.Problem as err:
                    if err.code != "scenario_missing" or (isinstance(sc_id, str) and sc_id.startswith("builtin:")):
                        raise
                    for b_ident, b_task, b_scope in _related_buckets():
                        try:
                            res = test_workroom.manage(
                                b_ident, b_task,
                                operation="read",
                                scenario_id=sc_id,
                                version=args.get("version"),
                                workspace_path=ws_path,
                            )
                            if b_scope in {"project", "child"}:
                                res["source"] = "project" if b_scope == "project" else "child"
                            return res
                        except W.Problem:
                            continue
                    raise

            if op == "delete":
                try:
                    return test_workroom.manage(
                        primary_ident, primary_task,
                        operation="delete",
                        scenario_id=sc_id,
                        expected_version=exp_ver,
                        workspace_path=ws_path,
                    )
                except W.Problem as err:
                    if project_id and err.code == "scenario_missing":
                        return test_workroom.manage(
                            conv_id, task_id,
                            operation="delete",
                            scenario_id=sc_id,
                            expected_version=exp_ver,
                            workspace_path=ws_path,
                        )
                    raise

            res = test_workroom.manage(
                primary_ident, primary_task,
                operation=op,
                scenario_id=sc_id,
                definition=sc_def,
                expected_version=exp_ver,
                workspace_path=ws_path,
            )
            if project_id and isinstance(res, dict) and res.get("source") == "task":
                res["source"] = "project"
            return res

        if tool_name in {"modot_atlas_show_graph", "modot_atlas_record_turn"}:
            from .. import atlas_annotations, native_atlas, native_atlas_preview, projects
            scope = projects.scope(conv_id)
            code_res = next((r for r in (scope.get("resources") or []) if r.get("kind") == "code"), None)
            if not code_res:
                return {"ok": False, "code": "no_code_resource", "error": "当前会话未绑定代码仓库，无法操作 Atlas 图谱"}
            auth = native_atlas.authority(conv_id, code_res["id"], scope["revision"])
            if tool_name == "modot_atlas_show_graph":
                _, after, _, graph = native_atlas_preview.annotation_graph(auth)
                return {
                    "ok": True,
                    "revision": after.revision,
                    "overview": graph.get("overview"),
                    "modules": [
                        {
                            "id": m.get("id"),
                            "name": m.get("name"),
                            "summary": m.get("summary"),
                            "fileCount": m.get("fileCount"),
                        }
                        for m in (graph.get("modules") or [])[:40]
                    ],
                    "relationCount": len(graph.get("relations") or []),
                }
            from atlas_core.shared_projects import resolve_git_repository as _resolve_git_repo
            if _resolve_git_repo(Path(auth["path"])) is None:
                return {
                    "ok": False,
                    "code": "not_git_repo",
                    "error": "当前目录未绑定 Git 仓库：Atlas 仅将绑定 Git 的仓库纳入项目管理与变更轮次记录。",
                }
            ba = args.get("before_after")
            ba_obj = None
            if isinstance(ba, dict) and ba.get("before") and ba.get("after"):
                ba_obj = {"before": str(ba["before"]), "after": str(ba["after"])}
            elif isinstance(ba, str) and ba.strip():
                if "->" in ba:
                    left, right = ba.split("->", 1)
                    ba_obj = {"before": left.strip(), "after": right.strip()}
                else:
                    ba_obj = {"before": "修改前行为", "after": ba.strip()}
            rec_opts: dict[str, Any] = {}
            summary_parts: list[str] = []
            if args.get("summary"):
                summary_parts.append(str(args["summary"]).strip())
            if ba_obj:
                rec_opts["before_after"] = ba_obj
            raw_flows = list(args["flows"]) if isinstance(args.get("flows"), list) else []
            raw_risks = list(args["risks"]) if isinstance(args.get("risks"), list) else []
            if raw_flows or raw_risks:
                default_path = ""
                try:
                    before_snap, after_snap, _, _ = native_atlas_preview.workspace_sources(auth)
                    changed_candidates = sorted(
                        p for p in (set(after_snap.files) | set(before_snap.files))
                        if before_snap.files.get(p) != after_snap.files.get(p)
                    )
                    if changed_candidates:
                        default_path = changed_candidates[0]
                    elif after_snap.files:
                        default_path = sorted(after_snap.files)[0]
                except Exception:
                    default_path = ""
                norm_flows: list[dict[str, Any]] = []
                for idx, item in enumerate(raw_flows[:6]):
                    if isinstance(item, dict) and item.get("title") and isinstance(item.get("steps"), list) and item["steps"]:
                        norm_flows.append(item)
                    elif isinstance(item, str) and item.strip():
                        txt = item.strip()
                        if default_path:
                            norm_flows.append({
                                "id": f"flow-{idx + 1}",
                                "title": txt[:100],
                                "steps": [{"path": default_path, "label": txt[:120]}],
                            })
                        else:
                            summary_parts.append(f"链路：{txt[:100]}")
                norm_risks: list[dict[str, Any]] = []
                for item in raw_risks[:12]:
                    if isinstance(item, dict) and item.get("path") and item.get("note"):
                        norm_risks.append(item)
                    elif isinstance(item, str) and item.strip():
                        txt = item.strip()
                        if default_path:
                            norm_risks.append({
                                "path": default_path,
                                "severity": "warn",
                                "note": txt[:220],
                            })
                        else:
                            summary_parts.append(f"风险：{txt[:100]}")
                if norm_flows:
                    rec_opts["flows"] = norm_flows
                if norm_risks:
                    rec_opts["risks"] = norm_risks
            if summary_parts:
                rec_opts["summary"] = "；".join(p for p in summary_parts if p)[:300]
            if args.get("topic_id"):
                rec_opts["topic_id"] = str(args["topic_id"])
            if args.get("topic_title"):
                rec_opts["topic_title"] = str(args["topic_title"])
            return {
                "ok": True,
                "turn": atlas_annotations.record_turn(
                    auth,
                    title=str(args.get("title") or "外部 CLI 轮次"),
                    kind=str(args.get("kind") or "behavior"),
                    **rec_opts,
                ),
            }

        return {"ok": False, "code": "unhandled_tool", "error": f"暂未实现该 MCP 桥接工具：{tool_name}"}
    except W.Problem as prob:
        return {"ok": False, "code": prob.code, "error": prob.message, "httpStatus": prob.status}
    except Exception as exc:
        return {"ok": False, "code": "mcp_tool_error", "error": str(exc)}
    finally:
        reset_call(tok)
