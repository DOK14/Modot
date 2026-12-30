#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Visible Plan / Todo state, native loop tools, and compaction/subagent anchors (M7-3)."""
from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable

from .filelock import FileLock, atomic_json, read_text

PLAN_FILENAME = "plan.json"
PLAN_LOCK_FILENAME = "plan.lock"
INHERITED_PLAN_FILENAME = "inherited-plan.json"
MAX_PLAN_ITEMS = 50
MAX_ID_LEN = 64
MAX_TITLE_LEN = 240
MAX_NOTE_LEN = 600

VALID_STATUSES: tuple[str, ...] = ("pending", "in_progress", "done", "blocked")
_STATUS_ALIASES: dict[str, str] = {
    "pending": "pending", "todo": "pending", "open": "pending", "not_started": "pending",
    "in_progress": "in_progress", "in-progress": "in_progress", "inprogress": "in_progress",
    "doing": "in_progress", "active": "in_progress", "running": "in_progress",
    "done": "done", "completed": "done", "complete": "done", "finished": "done",
    "blocked": "blocked", "stuck": "blocked", "waiting": "blocked",
}
_STATUS_GLYPH: dict[str, str] = {"done": "[x]", "in_progress": "[~]", "blocked": "[!]", "pending": "[ ]"}
_GLYPH_STATUS: dict[str, str] = {v: k for k, v in _STATUS_GLYPH.items()}

PLAN_ANCHOR_PREFIX = "[ACTIVE PLAN rev="
PLAN_ANCHOR_RE = re.compile(r"^\[ACTIVE PLAN rev=(\d+)\]")
_ANCHOR_ITEM_RE = re.compile(
    r"^\s*-\s*(\[[x~! ]\])\s+([A-Za-z0-9._:/-]{1,64}):\s*(.+?)(?:\s+\(note:\s*(.+)\))?\s*$"
)
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._:/-]+")
PLAN_TOOL_NAMES: tuple[str, ...] = ("update_plan", "get_plan")


def _clean_text(raw: Any, *, max_len: int, single_line: bool = True) -> str:
    if not isinstance(raw, str):
        raw = "" if raw is None else str(raw)
    cleaned = _CTRL_RE.sub("", raw)
    if single_line:
        cleaned = re.sub(r" {2,}", " ", re.sub(r"[\r\n\t]+", " ", cleaned))
    else:
        cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    return cleaned.strip()[:max_len]


def _normalize_status(raw: Any, *, strict: bool = True) -> str:
    mapped = _STATUS_ALIASES.get(str(raw or "").strip().lower().replace(" ", "_"))
    if mapped in VALID_STATUSES:
        return mapped
    if strict:
        raise ValueError(f"Invalid plan item status {raw!r}; expected one of {', '.join(VALID_STATUSES)}")
    return "pending"


def sanitize_item(raw: Any, index: int = 1, *, strict: bool = True) -> dict[str, Any]:
    """Validate and sanitize a single plan item."""
    if not isinstance(raw, dict):
        raise ValueError(f"Plan item #{index} must be an object")
    title = _clean_text(raw.get("title"), max_len=MAX_TITLE_LEN, single_line=True)
    if not title:
        raise ValueError(f"Plan item #{index} requires a non-empty title")
    raw_id = _clean_text(raw.get("id") or "", max_len=MAX_ID_LEN, single_line=True)
    safe_id = (_SAFE_ID_RE.sub("-", raw_id).strip("-")[:MAX_ID_LEN] if raw_id else "") or f"step-{index}"
    item: dict[str, Any] = {"id": safe_id, "title": title, "status": _normalize_status(raw.get("status", "pending"), strict=strict)}
    note = _clean_text(raw.get("note") or "", max_len=MAX_NOTE_LEN, single_line=True)
    if note:
        item["note"] = note
    return item


def normalize_items(raw_items: Any, *, strict: bool = True) -> list[dict[str, Any]]:
    """Validate, sanitize, and deduplicate a list of plan items (max 50)."""
    if not isinstance(raw_items, list):
        if strict:
            raise ValueError("items must be a list of plan item objects")
        return []
    if len(raw_items) > MAX_PLAN_ITEMS:
        if strict:
            raise ValueError(f"Plan supports at most {MAX_PLAN_ITEMS} items (got {len(raw_items)})")
        raw_items = raw_items[:MAX_PLAN_ITEMS]

    out: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, raw in enumerate(raw_items, start=1):
        try:
            item = sanitize_item(raw, idx, strict=strict)
        except ValueError:
            if strict:
                raise
            continue
        base_id, ident, suffix = item["id"], item["id"], 2
        while ident in used_ids:
            tag = f"-{suffix}"
            ident = base_id[: MAX_ID_LEN - len(tag)] + tag
            suffix += 1
        item["id"] = ident
        used_ids.add(ident)
        out.append(item)
    return out


def summarize_plan(items: Iterable[dict[str, Any]]) -> dict[str, int]:
    """Compute canonical progress counts and integer completion percent."""
    total = done = in_progress = pending = blocked = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        total += 1
        st = item.get("status", "pending")
        if st == "done":
            done += 1
        elif st == "in_progress":
            in_progress += 1
        elif st == "blocked":
            blocked += 1
        else:
            pending += 1
    percent = int(round((done / total) * 100)) if total > 0 else 0
    return {"total": total, "done": done, "inProgress": in_progress, "pending": pending, "blocked": blocked, "percent": percent}


def _make_plan_doc(session_id: str, items: list[dict[str, Any]], revision: int, updated_at: float) -> dict[str, Any]:
    return {
        "ok": True,
        "sessionId": session_id,
        "items": items,
        "revision": revision,
        "summary": summarize_plan(items),
        "updatedAt": updated_at,
    }


def resolve_session_dir(session_dir_or_id: Any) -> tuple[Path | None, str]:
    """Resolve either a Path / Session object or a workbench session_id string."""
    if session_dir_or_id is None:
        return None, ""
    if hasattr(session_dir_or_id, "dir") and getattr(session_dir_or_id, "dir", None):
        p = Path(session_dir_or_id.dir)
        return p, p.name
    if isinstance(session_dir_or_id, Path):
        return session_dir_or_id, session_dir_or_id.name
    raw = str(session_dir_or_id).strip()
    if not raw:
        return None, ""
    if ("/" in raw) or ("\\" in raw) or (len(raw) >= 2 and raw[1] == ":") or Path(raw).is_dir():
        p = Path(raw)
        return p, p.name
    if ".." in raw or not _SAFE_SID_RE.fullmatch(raw):
        raise ValueError(f"Invalid session_id: {raw!r}")
    from . import workbench as W

    data_root = W.P.data_root()
    runs_dir = data_root / "runs" / raw
    sessions_dir = data_root / "runs" / "sessions" / raw
    for cand in (runs_dir, sessions_dir):
        if (cand / PLAN_FILENAME).is_file():
            return cand, raw
    for cand in (runs_dir, sessions_dir):
        if cand.is_dir():
            return cand, raw
    return runs_dir, raw


def _read_plan_file(session_dir: Path, session_id: str) -> dict[str, Any] | None:
    path = session_dir / PLAN_FILENAME
    if not path.is_file():
        return None
    try:
        raw = json.loads(read_text(path))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    items = normalize_items(raw.get("items") or [], strict=False)
    rev = raw.get("revision", 0)
    revision = int(rev) if isinstance(rev, int) and not isinstance(rev, bool) and rev >= 0 else 0
    upd = raw.get("updatedAt", 0.0)
    updated_at = float(upd) if isinstance(upd, (int, float)) and not isinstance(upd, bool) else 0.0
    return _make_plan_doc(str(raw.get("sessionId") or session_id or session_dir.name), items, revision, updated_at)


def extract_plan_from_events(events: Iterable[dict[str, Any]], *, session_id: str = "") -> dict[str, Any] | None:
    """Reconstruct the latest plan state from timeline `plan_updated` events."""
    best: dict[str, Any] | None = None
    best_key: tuple[int, float, int] = (-1, -1.0, -1)
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict) or ev.get("act") != "plan_updated" or not isinstance(ev.get("items"), list):
            continue
        items = normalize_items(ev["items"], strict=False)
        rev_raw = ev.get("revision", 0)
        rev = int(rev_raw) if isinstance(rev_raw, int) and not isinstance(rev_raw, bool) and rev_raw >= 0 else 0
        upd_raw = ev.get("updatedAt", ev.get("at", 0.0))
        upd = float(upd_raw) if isinstance(upd_raw, (int, float)) and not isinstance(upd_raw, bool) else 0.0
        key = (rev, upd, idx)
        if key >= best_key:
            best_key = key
            best = _make_plan_doc(str(ev.get("sessionId") or session_id), items, rev, upd)
    return best


def _read_plan_from_events_file(session_dir: Path, session_id: str) -> dict[str, Any] | None:
    events_path = session_dir / "events.jsonl"
    if not events_path.is_file():
        return None
    matched: list[dict[str, Any]] = []
    try:
        with events_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"plan_updated"' not in line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("act") == "plan_updated":
                    matched.append(ev)
    except OSError:
        return None
    return extract_plan_from_events(matched, session_id=session_id) if matched else None


def get_plan(
    session_dir_or_id: Any,
    *,
    events: Iterable[dict[str, Any]] | None = None,
    state_store: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read current plan from `plan.json` and/or `plan_updated` events (HTTP contract)."""
    session_dir, session_id = resolve_session_dir(session_dir_or_id)
    disk_plan = _read_plan_file(session_dir, session_id) if session_dir is not None else None
    mem_plan: dict[str, Any] | None = None
    if state_store and isinstance(state_store.get("plan"), dict):
        stored = state_store["plan"]
        mem_plan = _make_plan_doc(
            str(stored.get("sessionId") or session_id),
            normalize_items(stored.get("items") or [], strict=False),
            int(stored.get("revision", 0) or 0),
            float(stored.get("updatedAt", 0.0) or 0.0),
        )
    event_plan = (
        extract_plan_from_events(events, session_id=session_id)
        if events is not None
        else (_read_plan_from_events_file(session_dir, session_id) if session_dir is not None else None)
    )
    candidates = [p for p in (disk_plan, mem_plan, event_plan) if p is not None]
    if not candidates:
        return _make_plan_doc(session_id, [], 0, 0.0)
    best = max(candidates, key=lambda p: (int(p.get("revision", 0)), float(p.get("updatedAt", 0.0))))
    return dict(best, sessionId=session_id) if (session_id and not best.get("sessionId")) else best


def format_plan_checklist(
    items: list[dict[str, Any]],
    *,
    revision: int = 0,
    summary: dict[str, int] | None = None,
) -> str:
    """Format compact checklist string with progress summary and remaining items."""
    summ = summary or summarize_plan(items)
    header = f"{PLAN_ANCHOR_PREFIX}{revision}] ({summ['done']}/{summ['total']} done, {summ['percent']}%)"
    if not items:
        return header + "\n(empty plan)"
    lines = [header]
    remaining: list[str] = []
    for item in items:
        glyph = _STATUS_GLYPH.get(item.get("status", "pending"), "[ ]")
        line = f"- {glyph} {item['id']}: {item['title']}"
        if item.get("note"):
            line += f" (note: {item['note']})"
        lines.append(line)
        if item.get("status") != "done":
            remaining.append(f"{item['id']} ({item.get('status', 'pending')})")
    if remaining:
        lines.append("Remaining: " + ", ".join(remaining[:12]))
    return "\n".join(lines)


def format_plan_anchor(plan: dict[str, Any] | None) -> str:
    """Build compact pinned context anchor `[ACTIVE PLAN rev=N] ...`, or '' if empty."""
    if not isinstance(plan, dict):
        return ""
    items = normalize_items(plan.get("items") or [], strict=False)
    if not items:
        return ""
    return format_plan_checklist(items, revision=int(plan.get("revision", 0) or 0), summary=summarize_plan(items))


def update_plan(
    session_dir_or_id: Any,
    items: list[dict[str, Any]],
    *,
    mode: str = "replace",
    emit: Callable[..., Any] | None = None,
    run_id: str | None = None,
    turn: int | None = None,
    source: str = "tool",
    state_store: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Upsert or replace the session plan, atomically persisting `plan.json`."""
    norm_mode = str(mode or "replace").strip().lower()
    if norm_mode not in ("replace", "upsert"):
        raise ValueError(f"Invalid mode {mode!r}; expected 'replace' or 'upsert'")
    incoming = normalize_items(items, strict=True)
    session_dir, session_id = resolve_session_dir(session_dir_or_id)

    def _apply(existing: dict[str, Any] | None) -> dict[str, Any]:
        prev_rev = int((existing or {}).get("revision", 0) or 0)
        if norm_mode == "upsert":
            merged = [dict(it) for it in ((existing or {}).get("items") or [])]
            by_id = {it["id"]: i for i, it in enumerate(merged) if isinstance(it, dict) and it.get("id")}
            for item in incoming:
                idx = by_id.get(item["id"])
                if idx is not None:
                    merged[idx] = dict(item)
                else:
                    by_id[item["id"]] = len(merged)
                    merged.append(dict(item))
            final_items = normalize_items(merged, strict=True)
        else:
            final_items = incoming
        return _make_plan_doc(session_id, final_items, prev_rev + 1, round(time.time(), 3))

    if session_dir is not None:
        session_dir.mkdir(parents=True, exist_ok=True)
        with FileLock(session_dir / PLAN_LOCK_FILENAME):
            existing = _read_plan_file(session_dir, session_id)
            if existing is None and state_store and isinstance(state_store.get("plan"), dict):
                existing = state_store["plan"]
            record = _apply(existing)
            atomic_json(session_dir / PLAN_FILENAME, record)
    else:
        record = _apply(state_store.get("plan") if isinstance(state_store, dict) else None)

    if isinstance(state_store, dict):
        state_store["plan"] = copy.deepcopy(record)

    if callable(emit):
        event_kw: dict[str, Any] = {
            "sessionId": record["sessionId"],
            "revision": record["revision"],
            "items": copy.deepcopy(record["items"]),
            "summary": dict(record["summary"]),
            "updatedAt": record["updatedAt"],
            "mode": norm_mode,
            "source": source,
        }
        if run_id:
            event_kw["run_id"] = run_id
        if turn is not None:
            event_kw["turn"] = turn
        emit("plan_updated", **event_kw)

    return dict(record, checklist=format_plan_checklist(record["items"], revision=record["revision"], summary=record["summary"]))


def describe_plan_result(tool_name: str, result: Any) -> str:
    """Human-readable one-line summary for `update_plan` / `get_plan` events."""
    verb = "更新计划" if tool_name == "update_plan" else "读取计划"
    if isinstance(result, dict) and isinstance(result.get("summary"), dict):
        summ = result["summary"]
        if "total" in summ and "done" in summ:
            rev = result.get("revision")
            rev_tag = f" r{rev}" if isinstance(rev, int) and rev > 0 else ""
            return f"{verb}{rev_tag}（{summ['done']}/{summ['total']} 已完成，{summ.get('percent', 0)}%）"
    return verb


def _parse_anchor_text(text: str) -> dict[str, Any] | None:
    m = PLAN_ANCHOR_RE.match(text.strip()) if isinstance(text, str) else None
    if not m:
        return None
    parsed: list[dict[str, Any]] = []
    for line in text.splitlines()[1:]:
        im = _ANCHOR_ITEM_RE.match(line)
        if not im:
            continue
        glyph, ident, title, note = im.groups()
        item: dict[str, Any] = {"id": ident.strip(), "title": title.strip(), "status": _GLYPH_STATUS.get(glyph, "pending")}
        if note and note.strip():
            item["note"] = note.strip()
        parsed.append(item)
    return _make_plan_doc("", normalize_items(parsed, strict=False), int(m.group(1)), 0.0) if parsed else None


def is_plan_anchor_message(message: Any) -> bool:
    return isinstance(message, dict) and isinstance(message.get("content"), str) and message["content"].lstrip().startswith(PLAN_ANCHOR_PREFIX)


def extract_plan_from_messages(messages: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    """Extract highest-revision active plan from message history (anchors, calls, results)."""
    best: dict[str, Any] | None = None
    best_rank: tuple[int, int] = (-1, -1)
    plan_call_ids: set[str] = set()

    def _consider(cand: dict[str, Any] | None, order: int) -> None:
        nonlocal best, best_rank
        if not cand or not cand.get("items"):
            return
        rank = (int(cand.get("revision", 0) or 0), order)
        if rank >= best_rank:
            best_rank, best = rank, cand

    for idx, msg in enumerate(messages or ()):
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.lstrip().startswith(PLAN_ANCHOR_PREFIX):
            _consider(_parse_anchor_text(content), idx)
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict) or (call.get("function") or {}).get("name") != "update_plan":
                continue
            if isinstance(call.get("id"), str) and call["id"]:
                plan_call_ids.add(call["id"])
            raw_args = (call.get("function") or {}).get("arguments")
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except (ValueError, TypeError):
                parsed_args = None
            if isinstance(parsed_args, dict) and isinstance(parsed_args.get("items"), list):
                items = normalize_items(parsed_args["items"], strict=False)
                if items:
                    _consider(_make_plan_doc("", items, max(1, (best or {}).get("revision", 0)), 0.0), idx)
        if msg.get("role") == "tool" and isinstance(content, str):
            cid = msg.get("tool_call_id")
            if cid in plan_call_ids or ('"items"' in content and '"revision"' in content and '"summary"' in content):
                try:
                    payload = json.loads(content)
                except (ValueError, TypeError):
                    payload = None
                if (isinstance(payload, dict) and payload.get("ok") is True and isinstance(payload.get("items"), list)
                        and isinstance(payload.get("summary"), dict) and "done" in payload["summary"]):
                    items = normalize_items(payload["items"], strict=False)
                    if items:
                        rev_raw = payload.get("revision", 0)
                        rev = int(rev_raw) if isinstance(rev_raw, int) and not isinstance(rev_raw, bool) else 0
                        _consider(_make_plan_doc(str(payload.get("sessionId") or ""), items, rev, float(payload.get("updatedAt", 0.0) or 0.0)), idx)
    return best


def resolve_active_plan(messages: Iterable[dict[str, Any]], *, session: Any = None) -> dict[str, Any] | None:
    """Resolve active plan from both session storage (`plan.json`) and message history."""
    candidates: list[dict[str, Any]] = []
    if session is not None:
        state_store = getattr(session, "_plan_state_store", None)
        sdir = getattr(session, "dir", None)
        if sdir is not None or isinstance(state_store, dict):
            try:
                sess_plan = get_plan(sdir, state_store=state_store)
                if sess_plan.get("items"):
                    candidates.append(sess_plan)
            except (OSError, ValueError):
                pass
    msg_plan = extract_plan_from_messages(messages)
    if msg_plan and msg_plan.get("items"):
        candidates.append(msg_plan)
    return max(candidates, key=lambda p: (int(p.get("revision", 0)), len(p.get("items") or ()))) if candidates else None


def _safe_anchor_insert_index(messages: list[dict[str, Any]]) -> int:
    idx = 0
    while idx < len(messages) and messages[idx].get("role") in {"system", "developer"}:
        idx += 1
    return idx


def _plan_meta(plan: dict[str, Any]) -> dict[str, Any]:
    return {"revision": plan["revision"], "summary": dict(plan["summary"]), "itemCount": len(plan["items"])}


def preserve_plan_in_compacted(
    messages: list[dict[str, Any]],
    source_messages: Iterable[dict[str, Any]],
    *,
    session: Any = None,
    source_indices: list[int | None] | None = None,
    anchor_role: str = "system",
) -> tuple[list[dict[str, Any]], list[int | None] | None, dict[str, Any] | None]:
    """Pin active plan checklist into compacted messages without breaking tool pairs."""
    plan = resolve_active_plan(source_messages, session=session)
    anchor_text = format_plan_anchor(plan)
    if not plan or not anchor_text:
        return messages, source_indices, None

    cleaned_msgs: list[dict[str, Any]] = []
    cleaned_idx: list[int | None] | None = [] if source_indices is not None else None
    for i, msg in enumerate(messages):
        if is_plan_anchor_message(msg):
            continue
        cleaned_msgs.append(msg)
        if cleaned_idx is not None:
            cleaned_idx.append(source_indices[i] if i < len(source_indices) else None)

    insert_at = _safe_anchor_insert_index(cleaned_msgs)
    cleaned_msgs.insert(insert_at, {"role": anchor_role, "content": anchor_text})
    if cleaned_idx is not None:
        cleaned_idx.insert(insert_at, None)
    return cleaned_msgs, cleaned_idx, _plan_meta(plan)


def preserve_plan_in_request_body(
    body: Any,
    source_messages: Iterable[dict[str, Any]],
    *,
    session: Any = None,
    handoff: dict[str, Any] | None = None,
) -> Any:
    """Pin active plan into a `RequestBody`, preserving `.parts` and attributes."""
    msgs = list(body.get("messages") or [])
    orig_parts = dict(getattr(body, "parts", {}) or {})
    orig_positions = dict(getattr(body, "source_positions", {}) or {})
    plan = resolve_active_plan(source_messages, session=session)
    anchor_text = format_plan_anchor(plan)
    if not plan or not anchor_text:
        return body

    if any(isinstance(m.get("content"), str) and m["content"] == anchor_text for m in msgs):
        if isinstance(handoff, dict):
            handoff["activePlan"] = _plan_meta(plan)
        return body

    kept = [(m, orig_parts.get(i, ()), orig_positions.get(i)) for i, m in enumerate(msgs) if not is_plan_anchor_message(m)]
    insert_at = _safe_anchor_insert_index([row[0] for row in kept])
    kept.insert(insert_at, ({"role": "system", "content": anchor_text}, (("runtimeUpdate", anchor_text),), None))
    new_msgs = [row[0] for row in kept]
    new_parts = {i: row[1] for i, row in enumerate(kept) if row[1]}
    new_positions = {i: row[2] for i, row in enumerate(kept) if row[2] is not None}

    from .context_manager import RequestBody, validate_pairs

    validate_pairs(new_msgs)
    updated = RequestBody(dict(body, messages=new_msgs), new_parts)
    for attr in ("output_from_default", "work_summary", "input_budget", "budget_deferred",
                 "budget_optional_retry", "retired_end", "summary_clipped", "context_surface"):
        if hasattr(body, attr):
            setattr(updated, attr, getattr(body, attr))
    if orig_positions or new_positions:
        updated.source_positions = new_positions
    if isinstance(handoff, dict):
        handoff["activePlan"] = _plan_meta(plan)
    return updated


def build_inherited_plan_snapshot(session_dir_or_id: Any) -> dict[str, Any] | None:
    """Create a read-only deep-copied parent plan snapshot for subagent/delegation context."""
    plan = get_plan(session_dir_or_id)
    if not plan.get("items"):
        return None
    return {
        "sessionId": plan["sessionId"],
        "revision": plan["revision"],
        "items": copy.deepcopy(plan["items"]),
        "summary": dict(plan["summary"]),
        "updatedAt": plan["updatedAt"],
        "anchor": format_plan_anchor(plan),
        "readonly": True,
    }


def make_plan_tools(
    session: Any = None,
    *,
    emit: Callable[..., Any] | None = None,
    run_id: str | None = None,
    turn_getter: Callable[[], int] | None = None,
    state_store: dict[str, Any] | None = None,
) -> list[Any]:
    """Construct native loop `Tool` instances for `update_plan` and `get_plan`."""
    from .tool_impl.core import Tool

    store = state_store if isinstance(state_store, dict) else {}
    if session is not None and isinstance(getattr(session, "_plan_state_store", None), dict):
        store = session._plan_state_store
    elif session is not None:
        try:
            session._plan_state_store = store
        except Exception:
            pass

    def _run_update_plan(items: list[dict[str, Any]], mode: str = "replace") -> dict[str, Any]:
        try:
            turn = turn_getter() if callable(turn_getter) else None
            return update_plan(session, items, mode=mode, emit=emit, run_id=run_id, turn=turn, source="native_tool", state_store=store)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_plan", "error": str(exc)}

    def _run_get_plan() -> dict[str, Any]:
        plan = get_plan(session, state_store=store)
        return dict(plan, checklist=format_plan_checklist(plan["items"], revision=plan["revision"], summary=plan["summary"]))

    update_params = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "maxItems": MAX_PLAN_ITEMS,
                "description": "Ordered checklist items (max 50).",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "Stable item identifier"},
                        "title": {"type": "string", "description": "Concise step title"},
                        "status": {"type": "string", "enum": list(VALID_STATUSES), "description": "Current step status"},
                        "note": {"type": "string", "description": "Optional brief note or blocker"},
                    },
                    "required": ["title", "status"],
                    "additionalProperties": False,
                },
            },
            "mode": {"type": "string", "enum": ["replace", "upsert"], "description": "replace (default) or upsert by id."},
        },
        "required": ["items"],
        "additionalProperties": False,
    }
    return [
        Tool(
            name="update_plan",
            description="Create, replace, or upsert the visible step-by-step execution checklist (max 50 items) preserved across compaction.",
            parameters=update_params,
            fn=_run_update_plan,
            zone="offflow",
            danger=False,
            readonly=False,
            kind="output",
        ),
        Tool(
            name="get_plan",
            description="Read the current visible execution plan checklist, revision, and completion summary.",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            fn=_run_get_plan,
            zone="offflow",
            danger=False,
            readonly=True,
            kind="read",
        ),
    ]


def bind_plan_tools(
    registry: Any,
    session: Any = None,
    *,
    emit: Callable[..., Any] | None = None,
    run_id: str | None = None,
    turn_getter: Callable[[], int] | None = None,
    enable: bool = True,
) -> Any:
    """Return a non-mutating registry copy with `update_plan` and `get_plan` bound."""
    if not enable or registry is None or not hasattr(registry, "get") or not hasattr(registry, "add"):
        return registry
    bound = copy.copy(registry)
    if hasattr(bound, "_tools") and isinstance(bound._tools, dict):
        bound._tools = dict(bound._tools)
        if hasattr(bound, "_registrations") and hasattr(bound._registrations, "bind_root"):
            bound._registrations.bind_root(bound._tools)
    if hasattr(bound, "_omitted") and isinstance(bound._omitted, set):
        bound._omitted = set(bound._omitted)

    added: list[str] = []
    for tool in make_plan_tools(session=session, emit=emit, run_id=run_id, turn_getter=turn_getter):
        if bound.get(tool.name) is None:
            bound.add(tool)
            added.append(tool.name)
    visible = getattr(bound, "_visible_names", None)
    if visible is not None and added:
        omitted = getattr(bound, "_omitted", set()) or set()
        bound._visible_names = frozenset(set(visible) | {n for n in added if n not in omitted})
    return bound
