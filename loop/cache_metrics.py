#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Prompt Cache Hit-Rate Tracker and Prefix Stability Checker (M7-6).

Tracks per-turn prompt cache read/write usage, hit rates, estimated USD savings,
and mid-session prefix stability without ever persisting raw prompt text or secrets.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from . import paths as P
from .filelock import FileLock, read_text as _read_text_retry

SCHEMA_VERSION = 1
MAX_TURNS = 500
MAX_SESSIONS = 200
MAX_DRIFTS_PER_SESSION = 50
UNIT_TOKENS = 1_000_000

CAUSE_SYSTEM_PROMPT_CHANGED = "system_prompt_changed"
CAUSE_TIMESTAMP_OR_NONCE = "timestamp_or_nonce_detected"
CAUSE_TOOL_ORDER_CHANGED = "tool_order_changed"
CAUSE_TOOL_SCHEMA_CHANGED = "tool_schema_changed"

DRIFT_HINTS: dict[str, str] = {
    CAUSE_TIMESTAMP_OR_NONCE: (
        "System prompt contains volatile timestamp or nonce values; move dynamic clock/ID "
        "fields out of the system prefix into user messages to preserve cache hits."
    ),
    CAUSE_TOOL_ORDER_CHANGED: (
        "Tool declaration order changed mid-session; sort tool definitions deterministically "
        "before dispatching model requests."
    ),
    CAUSE_TOOL_SCHEMA_CHANGED: (
        "Tool declarations or parameter schemas changed mid-session; keep registered tools "
        "stable within a session to avoid prefix cache invalidation."
    ),
    CAUSE_SYSTEM_PROMPT_CHANGED: (
        "System prompt prefix changed mid-session; append dynamic context in trailing turns "
        "rather than mutating the leading system prompt."
    ),
}

DEFAULT_REFERENCE_INPUT_USD_PER_M = 2.0
DEFAULT_CACHE_DISCOUNT_RATIO = 0.75

# Match volatile tokens (timestamps, dates, UUIDs, request nonces) so drift attribution
# separates clock/nonce churn from real prompt edits using one-way hashes only.
_VOLATILE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ISO_TS", re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")),
    ("RFC_DATE", re.compile(r"\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4}\s+\d{2}:\d{2}:\d{2}\s+(?:GMT|UTC|[+-]\d{4})\b")),
    ("UUID", re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")),
    ("LABELED_NONCE", re.compile(r"(?i)\b(?:nonce|request[_-]?id|trace[_-]?id|correlation[_-]?id|run[_-]?id|session[_-]?nonce|timestamp|epoch|ts)\s*[:=]\s*[\"']?[A-Za-z0-9_.:+-]{4,}[\"']?")),
    ("DATE", re.compile(r"\b\d{4}[-/]\d{2}[-/]\d{2}\b")),
    ("TIME", re.compile(r"\b\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")),
    ("UNIX_TS", re.compile(r"\b1[5-9]\d{8}(?:\d{3})?\b")),
    ("HEX_NONCE", re.compile(r"\b0x[0-9a-fA-F]{8,}\b")),
)

_LOCK = threading.RLock()
_STORES: dict[str, tuple[tuple[int, int, int] | None, dict[str, Any]]] = {}


def metrics_path() -> Path:
    """Return atomic JSON persistence path under `<data_root>/metrics/cache_metrics.json`."""
    return P.data_root() / "metrics" / "cache_metrics.json"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    try:
        iv = int(value)
    except (TypeError, ValueError):
        return 0
    return iv if iv > 0 else 0


def _safe_nonneg_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        fv = float(value)
    except (TypeError, ValueError):
        return 0.0
    return fv if (math.isfinite(fv) and fv >= 0.0) else 0.0


def _stringify_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(item["text"] if item.get("type") == "text" and isinstance(item.get("text"), str) else _canonical_json(item))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return _canonical_json(content) if isinstance(content, dict) else str(content)


def _extract_system_prefix(messages: Any) -> str:
    if not isinstance(messages, (list, tuple)):
        return ""
    parts: list[str] = []
    for msg in messages:
        role = str((msg.get("role") if isinstance(msg, dict) else getattr(msg, "role", "")) or "").strip().lower()
        content = msg.get("content") if isinstance(msg, dict) else getattr(msg, "content", None)
        if role in ("system", "developer"):
            parts.append(_stringify_content(content))
        else:
            break
    return "\n\n---\n\n".join(parts)


def _normalize_volatile(text: str) -> tuple[str, int, str]:
    """Replace volatile timestamp/UUID/nonce tokens; return (normalized, count, tokens_hash)."""
    if not text:
        return "", 0, ""
    found: list[str] = []
    normalized = text
    for label, pattern in _VOLATILE_PATTERNS:
        def _repl(match: re.Match[str], _label: str = label) -> str:
            found.append(f"{_label}:{match.group(0)}")
            return f"<{_label}>"
        normalized = pattern.sub(_repl, normalized)
    return (normalized, len(found), _sha256_text("\n".join(found))) if found else (normalized, 0, "")


def _canonicalize_tool_item(item: Any) -> str:
    if isinstance(item, dict):
        core = dict(item["function"]) if (item.get("type") == "function" and isinstance(item.get("function"), dict)) else dict(item)
        return _canonical_json(core)
    return _canonical_json(str(item))


def _canonicalize_tools(tools: Any) -> tuple[str, str, int]:
    """Return (ordered_tools_hash, order_insensitive_tools_hash, tool_count)."""
    if not isinstance(tools, (list, tuple)) or not tools:
        empty = _sha256_text("[]")
        return empty, empty, 0
    canonical_items = [_canonicalize_tool_item(item) for item in tools]
    return (
        _sha256_text(_canonical_json(canonical_items)),
        _sha256_text(_canonical_json(sorted(canonical_items))),
        len(canonical_items),
    )


def compute_prefix_fingerprint(*, system_prompt: Any = None, messages: Any = None, tools: Any = None) -> dict[str, Any]:
    """Compute canonical SHA-256 hashes of `(system_prompt_prefix, tool_declarations)`.

    Returns only cryptographic hashes and counts — never raw prompt text or secrets.
    """
    sys_text = _stringify_content(system_prompt) if system_prompt is not None else _extract_system_prefix(messages)
    sys_hash = _sha256_text(sys_text)
    norm_sys, volatile_count, volatile_hash = _normalize_volatile(sys_text)
    tools_hash, tools_unordered_hash, tool_count = _canonicalize_tools(tools)
    prefix_hash = _sha256_text(_canonical_json({"systemHash": sys_hash, "toolsHash": tools_hash}))
    return {
        "prefixHash": prefix_hash,
        "systemHash": sys_hash,
        "systemNormalizedHash": _sha256_text(norm_sys),
        "volatileCount": volatile_count,
        "volatileTokensHash": volatile_hash,
        "toolsHash": tools_hash,
        "toolsOrderInsensitiveHash": tools_unordered_hash,
        "toolCount": tool_count,
    }


def stamp_request_prefix(body: Any) -> dict[str, Any]:
    """Compute prefix fingerprint for an outbound provider request body without mutating dicts."""
    if not isinstance(body, dict):
        return compute_prefix_fingerprint()
    fp = compute_prefix_fingerprint(messages=body.get("messages"), tools=body.get("tools"))
    try:
        setattr(body, "_prefix_fingerprint", fp)
    except AttributeError:
        pass
    return fp


def _coerce_prefix_descriptor(entry: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(entry, dict):
        return compute_prefix_fingerprint()
    if any(k in entry for k in ("system", "system_prompt", "systemPrompt", "messages", "tools")):
        sys_val = next((entry[k] for k in ("system", "system_prompt", "systemPrompt") if k in entry and entry[k] is not None), None)
        return compute_prefix_fingerprint(system_prompt=sys_val, messages=entry.get("messages"), tools=entry.get("tools"))
    sys_hash = str(entry.get("systemHash") or "")
    tools_hash = str(entry.get("toolsHash") or "")
    prefix_hash = str(entry.get("prefixHash") or "")
    if not prefix_hash and (sys_hash or tools_hash):
        prefix_hash = _sha256_text(_canonical_json({"systemHash": sys_hash, "toolsHash": tools_hash}))
    return {
        "prefixHash": prefix_hash,
        "systemHash": sys_hash,
        "systemNormalizedHash": str(entry.get("systemNormalizedHash") or sys_hash),
        "volatileCount": _safe_nonneg_int(entry.get("volatileCount")),
        "volatileTokensHash": str(entry.get("volatileTokensHash") or ""),
        "toolsHash": tools_hash,
        "toolsOrderInsensitiveHash": str(entry.get("toolsOrderInsensitiveHash") or tools_hash),
        "toolCount": _safe_nonneg_int(entry.get("toolCount")),
    }


def _classify_drift_cause(prev: dict[str, Any], curr: dict[str, Any]) -> str:
    prev_sys, curr_sys = str(prev.get("systemHash") or ""), str(curr.get("systemHash") or "")
    prev_tools, curr_tools = str(prev.get("toolsHash") or ""), str(curr.get("toolsHash") or "")
    sys_changed = bool(prev_sys or curr_sys) and prev_sys != curr_sys
    tools_changed = bool(prev_tools or curr_tools) and prev_tools != curr_tools

    if sys_changed:
        prev_norm, curr_norm = str(prev.get("systemNormalizedHash") or ""), str(curr.get("systemNormalizedHash") or "")
        if prev_norm and prev_norm == curr_norm:
            return CAUSE_TIMESTAMP_OR_NONCE
        prev_vol, curr_vol = str(prev.get("volatileTokensHash") or ""), str(curr.get("volatileTokensHash") or "")
        if prev_vol != curr_vol and (_safe_nonneg_int(curr.get("volatileCount")) > 0 or _safe_nonneg_int(prev.get("volatileCount")) > 0):
            return CAUSE_TIMESTAMP_OR_NONCE

    if tools_changed:
        prev_unord = str(prev.get("toolsOrderInsensitiveHash") or "")
        curr_unord = str(curr.get("toolsOrderInsensitiveHash") or "")
        if prev_unord and prev_unord == curr_unord:
            return CAUSE_TOOL_ORDER_CHANGED
        if not sys_changed:
            return CAUSE_TOOL_SCHEMA_CHANGED

    if sys_changed:
        return CAUSE_SYSTEM_PROMPT_CHANGED
    return CAUSE_TOOL_SCHEMA_CHANGED if tools_changed else CAUSE_SYSTEM_PROMPT_CHANGED


def _make_drift_entry(turn_index: int, prev: dict[str, Any], curr: dict[str, Any], ts: float) -> dict[str, Any]:
    cause = _classify_drift_cause(prev, curr)
    return {
        "turnIndex": int(turn_index),
        "prevHash": str(prev.get("prefixHash") or ""),
        "nextHash": str(curr.get("prefixHash") or ""),
        "cause": cause,
        "hint": DRIFT_HINTS.get(cause, DRIFT_HINTS[CAUSE_SYSTEM_PROMPT_CHANGED]),
        "ts": round(float(ts), 3),
    }


def audit_prefix_stability(turn_prefixes: list[dict[str, Any]]) -> dict[str, Any]:
    """Pure deterministic prefix-stability audit across an ordered list of turn descriptors."""
    if not turn_prefixes:
        return {"stable": True, "turns": 0, "consecutiveStableTurns": 0, "driftCount": 0, "lastPrefixHash": "", "drifts": [], "prefixHashes": []}
    prev: dict[str, Any] | None = None
    consecutive = 0
    drifts: list[dict[str, Any]] = []
    hashes: list[str] = []
    now = time.time()
    for idx, raw in enumerate(turn_prefixes, 1):
        curr = _coerce_prefix_descriptor(raw)
        h = str(curr.get("prefixHash") or "")
        hashes.append(h)
        if prev is None:
            consecutive = 1
        elif h == str(prev.get("prefixHash") or ""):
            consecutive += 1
        else:
            drifts.append(_make_drift_entry(idx, prev, curr, now))
            consecutive = 1
        prev = curr
    return {
        "stable": len(drifts) == 0,
        "turns": len(turn_prefixes),
        "consecutiveStableTurns": consecutive,
        "driftCount": len(drifts),
        "lastPrefixHash": hashes[-1] if hashes else "",
        "drifts": drifts,
        "prefixHashes": hashes,
    }


def _reference_pricing_for_model(model: str) -> tuple[float, float]:
    """Return (reference_input_usd_per_1m, cache_read_discount_ratio) for savings estimation."""
    m = str(model or "").strip().lower()
    if "claude" in m or "anthropic" in m:
        return (15.0 if "opus" in m else 0.80 if "haiku" in m else 3.0), 0.90
    if "deepseek" in m:
        return 0.28, 0.90
    if "gemini" in m:
        return (0.30 if "flash" in m else 1.25), 0.75
    if any(tok in m for tok in ("gpt-", "o1", "o3", "o4", "openai")):
        return (0.40 if ("mini" in m or "nano" in m) else 2.50), 0.50
    return DEFAULT_REFERENCE_INPUT_USD_PER_M, DEFAULT_CACHE_DISCOUNT_RATIO


def estimate_cache_savings_usd(
    model: str,
    cache_read_tokens: int,
    *,
    input_rate_per_m: float | None = None,
    cache_read_rate_per_m: float | None = None,
) -> float:
    """Estimate USD saved by prompt cache read tokens without mutating cost.py billing rules."""
    cr = _safe_nonneg_int(cache_read_tokens)
    if cr <= 0:
        return 0.0
    ref_in, discount = _reference_pricing_for_model(model)
    in_rate = _safe_nonneg_float(input_rate_per_m) if input_rate_per_m is not None else 0.0
    if in_rate <= 0.0:
        try:
            from . import cost as _COST
            configured = _COST.rate(model)
            if isinstance(configured, dict) and _safe_nonneg_float(configured.get("in")) > 0.0:
                in_rate = _safe_nonneg_float(configured.get("in"))
        except Exception:
            pass
    in_rate = in_rate if in_rate > 0.0 else ref_in
    per_m_saved = max(0.0, in_rate - _safe_nonneg_float(cache_read_rate_per_m)) if cache_read_rate_per_m is not None else (in_rate * discount)
    return round((cr * per_m_saved) / UNIT_TOKENS, 8)


def _store_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _empty_store() -> dict[str, Any]:
    return {"version": SCHEMA_VERSION, "turns": [], "sessions": {}}


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _load_store_unlocked(path: Path, *, force_reload: bool = False) -> dict[str, Any]:
    key = _store_key(path)
    sig = _stat_sig(path)
    if not force_reload:
        cached = _STORES.get(key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    doc = _empty_store()
    if sig is not None:
        try:
            raw = json.loads(_read_text_retry(path))
            if isinstance(raw, dict):
                if isinstance(raw.get("turns"), list):
                    doc["turns"] = [t for t in raw["turns"] if isinstance(t, dict)][-MAX_TURNS:]
                if isinstance(raw.get("sessions"), dict):
                    doc["sessions"] = {str(k): v for k, v in raw["sessions"].items() if isinstance(v, dict)}
        except (OSError, ValueError):
            doc = _empty_store()
    _STORES[key] = (sig, doc)
    return doc


def _replace_atomic_retry(src: Path, dst: Path) -> None:
    deadline = time.monotonic() + 1.0
    while True:
        try:
            os.replace(str(src), str(dst))
            return
        except PermissionError as err:
            transient = getattr(err, "winerror", None) in (5, 32, 33) or err.errno == 13
            if os.name != "nt" or not transient or time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _persist_store_unlocked(path: Path, store: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(store, ensure_ascii=False, separators=(",", ":")), encoding="utf-8", newline="\n")
        _replace_atomic_retry(tmp, path)
        _STORES[_store_key(path)] = (_stat_sig(path), store)
    except OSError:
        pass
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _trim_sessions_unlocked(sessions: dict[str, dict[str, Any]]) -> None:
    if len(sessions) <= MAX_SESSIONS:
        return
    ordered = sorted(sessions.items(), key=lambda kv: float(kv[1].get("updatedAt") or 0.0))
    for sid, _ in ordered[: len(sessions) - MAX_SESSIONS]:
        sessions.pop(sid, None)


def _update_session_prefix_unlocked(sessions: dict[str, dict[str, Any]], session_id: str, fp: dict[str, Any], ts: float) -> dict[str, Any] | None:
    if not session_id or not fp.get("prefixHash"):
        return None
    state = sessions.get(session_id)
    if not isinstance(state, dict):
        state = {"turnCount": 0, "consecutiveStableTurns": 0, "driftCount": 0, "lastPrefix": None, "drifts": [], "updatedAt": ts}
        sessions[session_id] = state
    state["turnCount"] = _safe_nonneg_int(state.get("turnCount")) + 1
    state["updatedAt"] = round(float(ts), 3)
    prev = state.get("lastPrefix")
    drift_entry: dict[str, Any] | None = None
    if not isinstance(prev, dict) or not prev.get("prefixHash"):
        state["consecutiveStableTurns"] = 1
    elif str(prev.get("prefixHash")) == str(fp["prefixHash"]):
        state["consecutiveStableTurns"] = _safe_nonneg_int(state.get("consecutiveStableTurns")) + 1
    else:
        drift_entry = _make_drift_entry(state["turnCount"], prev, fp, ts)
        state["driftCount"] = _safe_nonneg_int(state.get("driftCount")) + 1
        drifts = state.setdefault("drifts", [])
        drifts.append(drift_entry)
        if len(drifts) > MAX_DRIFTS_PER_SESSION:
            del drifts[:-MAX_DRIFTS_PER_SESSION]
        state["consecutiveStableTurns"] = 1
    state["lastPrefix"] = {
        k: (str(fp.get(k) or "") if k.endswith("Hash") else _safe_nonneg_int(fp.get(k)))
        for k in ("prefixHash", "systemHash", "systemNormalizedHash", "volatileCount", "volatileTokensHash", "toolsHash", "toolsOrderInsensitiveHash", "toolCount")
    }
    _trim_sessions_unlocked(sessions)
    return drift_entry


def record_turn(
    *,
    session_id: str = "",
    model: str = "",
    input_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    output_tokens: int = 0,
    estimated_savings_usd: float | None = None,
    prefix_info: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    system_prompt: Any = None,
    tools: Any = None,
    track_prefix: bool = True,
    ts: float | None = None,
) -> dict[str, Any]:
    """Record one model turn's cache telemetry and prefix stability atomically."""
    now = time.time() if ts is None else float(ts)
    sid = str(session_id or "").strip() or "default"
    model_name = str(model or "").strip()
    raw_in, cr, cw, out = _safe_nonneg_int(input_tokens), _safe_nonneg_int(cache_read_tokens), _safe_nonneg_int(cache_write_tokens), _safe_nonneg_int(output_tokens)
    effective_in = (raw_in + cr + cw) if (cr > raw_in) else raw_in
    hit_rate = round(min(1.0, cr / effective_in), 4) if effective_in > 0 else 0.0
    savings = estimate_cache_savings_usd(model_name, cr) if estimated_savings_usd is None else round(_safe_nonneg_float(estimated_savings_usd), 8)

    fp: dict[str, Any] | None = None
    if isinstance(prefix_info, dict) and prefix_info.get("prefixHash"):
        fp = _coerce_prefix_descriptor(prefix_info)
    elif isinstance(body, dict):
        cached_fp = getattr(body, "_prefix_fingerprint", None)
        fp = cached_fp if (isinstance(cached_fp, dict) and cached_fp.get("prefixHash")) else compute_prefix_fingerprint(messages=body.get("messages"), tools=body.get("tools"))
    elif system_prompt is not None or tools is not None:
        fp = compute_prefix_fingerprint(system_prompt=system_prompt, tools=tools)

    record = {
        "ts": round(now, 3), "sessionId": sid, "model": model_name,
        "inputTokens": effective_in, "cacheReadTokens": cr, "cacheWriteTokens": cw, "outputTokens": out,
        "hitRate": hit_rate, "estimatedSavingsUsd": savings,
        "prefixHash": str(fp.get("prefixHash") or "") if fp else "",
        "systemHash": str(fp.get("systemHash") or "") if fp else "",
        "toolsHash": str(fp.get("toolsHash") or "") if fp else "",
    }
    path = metrics_path()
    with _LOCK:
        try:
            with FileLock(path.with_suffix(".lock"), timeout=5):
                store = _load_store_unlocked(path, force_reload=True)
                turns: list[dict[str, Any]] = store["turns"]
                turns.append(record)
                if len(turns) > MAX_TURNS:
                    del turns[:-MAX_TURNS]
                if track_prefix and fp is not None:
                    _update_session_prefix_unlocked(store["sessions"], sid, fp, now)
                _persist_store_unlocked(path, store)
        except (OSError, TimeoutError):
            store = _load_store_unlocked(path)
            turns = store["turns"]
            turns.append(record)
            if len(turns) > MAX_TURNS:
                del turns[:-MAX_TURNS]
            if track_prefix and fp is not None:
                _update_session_prefix_unlocked(store["sessions"], sid, fp, now)
    return dict(record)


def _aggregate_turns(turns: list[dict[str, Any]]) -> dict[str, Any]:
    in_tot = sum(_safe_nonneg_int(r.get("inputTokens")) for r in turns)
    cr_tot = sum(_safe_nonneg_int(r.get("cacheReadTokens")) for r in turns)
    cw_tot = sum(_safe_nonneg_int(r.get("cacheWriteTokens")) for r in turns)
    savings_tot = sum(_safe_nonneg_float(r.get("estimatedSavingsUsd")) for r in turns)
    return {
        "turns": len(turns),
        "inputTokens": in_tot,
        "cacheReadTokens": cr_tot,
        "cacheWriteTokens": cw_tot,
        "hitRate": round(min(1.0, cr_tot / in_tot), 4) if in_tot > 0 else 0.0,
        "estimatedSavingsUsd": round(savings_tot, 6),
    }


def _stability_for_session(state: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {"stable": True, "consecutiveStableTurns": 0, "driftCount": 0, "lastPrefixHash": "", "drifts": []}
    drift_count = _safe_nonneg_int(state.get("driftCount"))
    last_prefix = state.get("lastPrefix") if isinstance(state.get("lastPrefix"), dict) else {}
    return {
        "stable": drift_count == 0,
        "consecutiveStableTurns": _safe_nonneg_int(state.get("consecutiveStableTurns")),
        "driftCount": drift_count,
        "lastPrefixHash": str(last_prefix.get("prefixHash") or ""),
        "drifts": [dict(d) for d in (state.get("drifts") or []) if isinstance(d, dict)][-20:],
    }


def _stability_global(sessions: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not sessions:
        return _stability_for_session(None)
    ordered = sorted(sessions.items(), key=lambda kv: float(kv[1].get("updatedAt") or 0.0))
    latest_state = ordered[-1][1]
    total_drifts = sum(_safe_nonneg_int(st.get("driftCount")) for _, st in ordered)
    all_drifts = [
        {**d, "sessionId": d.get("sessionId") or sid}
        for sid, st in ordered for d in (st.get("drifts") or ()) if isinstance(d, dict)
    ]
    all_drifts.sort(key=lambda d: float(d.get("ts") or 0.0))
    last_prefix = latest_state.get("lastPrefix") if isinstance(latest_state.get("lastPrefix"), dict) else {}
    return {
        "stable": total_drifts == 0,
        "consecutiveStableTurns": _safe_nonneg_int(latest_state.get("consecutiveStableTurns")),
        "driftCount": total_drifts,
        "lastPrefixHash": str(last_prefix.get("prefixHash") or ""),
        "drifts": all_drifts[-20:],
    }


def get_cache_metrics_summary(session_id: str | None = None, limit_turns: int = 20) -> dict[str, Any]:
    """Return global + optional per-session prompt cache metrics and prefix stability."""
    try:
        cap = max(1, min(MAX_TURNS, int(limit_turns)))
    except (TypeError, ValueError):
        cap = 20
    sid = str(session_id or "").strip() or None
    path = metrics_path()
    with _LOCK:
        store = _load_store_unlocked(path)
        turns = list(store.get("turns") or [])
        sessions = dict(store.get("sessions") or {})
    global_bucket = _aggregate_turns(turns)
    if sid:
        session_turns = [t for t in turns if t.get("sessionId") == sid]
        return {
            "ok": True,
            "global": global_bucket,
            "session": {"sessionId": sid, **_aggregate_turns(session_turns)},
            "prefixStability": _stability_for_session(sessions.get(sid)),
            "recentTurns": [dict(t) for t in session_turns[-cap:]],
        }
    return {
        "ok": True,
        "global": global_bucket,
        "session": None,
        "prefixStability": _stability_global(sessions),
        "recentTurns": [dict(t) for t in turns[-cap:]],
    }


def reset_cache_metrics(*, clear_disk: bool = True) -> None:
    """Clear in-memory (and optionally on-disk) cache metrics for the current data root."""
    path = metrics_path()
    with _LOCK:
        _STORES.pop(_store_key(path), None)
        if clear_disk and path.is_file():
            try:
                with FileLock(path.with_suffix(".lock"), timeout=5):
                    if path.is_file():
                        path.unlink()
            except (OSError, TimeoutError):
                pass
