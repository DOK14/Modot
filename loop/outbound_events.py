"""Stdlib-only thread-safe outbound event bus, SSE formatter, loopback callbacks, and host-context store.

Provides M4-1 embedded-host primitives:
- Monotonic event bus with bounded replay ring buffer and gapless `Last-Event-ID` subscriptions
- Clean Server-Sent Events (SSE) wire framing and keepalive comments
- Strict loopback-only `callbackUrl` validation and non-blocking async HMAC-SHA256 dispatcher
- Per-session non-chat `host-context` persistence under `<data_root>/host-context/<safe_session_id>.json`
- Lightweight read-only pending-approval polling bridge for cross-process approval notifications
"""

from __future__ import annotations

import collections
from copy import deepcopy
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import uuid

DEFAULT_BUFFER_SIZE = 2000
DEFAULT_SUBSCRIBER_QUEUE_SIZE = 1024
DEFAULT_CALLBACK_QUEUE_SIZE = 1024
DEFAULT_CALLBACK_TIMEOUT_SEC = 2.0
DEFAULT_MAX_CALLBACKS = 64
DEFAULT_SSE_KEEPALIVE_SEC = 15.0
MAX_URL_LENGTH = 2048
MAX_SECRET_LENGTH = 512
MAX_HOST_CONTEXT_BYTES = 256 * 1024
MAX_EVENT_TYPE_LENGTH = 96

KNOWN_EVENT_TYPES: frozenset[str] = frozenset({
    "run.started",
    "run.completed",
    "run.failed",
    "approval.requested",
    "approval.decided",
    "artifact.created",
    "host_context.updated",
})

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_CALLBACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|secret|api[_-]?key|apikey|authorization|credential"
    r"|access[_-]?token|auth[_-]?token|private[_-]?key|mcp[_-]?token"
    r"|client[_-]?secret|x[-_]?harness[-_]?token|x[-_]?modot[-_]?mcp[-_]?token|^token$)"
)

_REDACT_MASK = "[REDACTED]"


def _build_secret_patterns() -> tuple[tuple[re.Pattern[str], str], ...]:
    """Compile high-confidence secret regexes dynamically without embedding raw token literals."""
    pem_begin = "-----" + "BEGIN " + r"[A-Z ]*" + "PRIVATE" + r" KEY-----"
    pem_end = "-----" + "END " + r"[A-Z ]*" + "PRIVATE" + r" KEY-----"
    return (
        (re.compile(pem_begin + r"[\s\S]*?" + pem_end), "private-key"),
        (re.compile(r"\b" + "sk" + r"-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}"), "api-key"),
        (re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"), "cloud-key"),
        (re.compile(r"\b(?:" + "gh" + r"[pousr])_[A-Za-z0-9]{20,}"), "git-token"),
        (re.compile(r"\b" + "github_" + "pat_" + r"[A-Za-z0-9_]{20,}"), "git-pat"),
        (re.compile(r"\b" + "xo" + r"x[baprs]-[A-Za-z0-9-]{10,}"), "chat-token"),
        (re.compile(r"\b" + "AI" + "za" + r"[0-9A-Za-z_-]{30,}"), "cloud-api-key"),
        (re.compile(r"\b" + "mmcp" + r"_[A-Za-z0-9_.\-:]{16,}"), "mcp-token"),
    )


_SECRET_PATTERNS = _build_secret_patterns()
_AUTH_HEADER_VALUE_RE = re.compile(
    r"(?i)((?:proxy-)?authorization\s*:\s*(?:bearer|basic)\s+)[^\s'\"`]+"
)
_URL_CREDS_RE = re.compile(r"(?i)((?:https?|ssh)://)[^/\s@]+:[^/\s@]+@")
_CONFIG_ASSIGNMENT_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_.-]*?)(?:api[_-]?key|apikey|secret|passwd|password|access[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key|mcp[_-]?token))(["']?\s*[:=]\s*["']?)([A-Za-z0-9_\-+/=.]{16,})"""
)
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(?:x{4,}|\*{4,}|\.{4,}|changeme|your[_-]?|placeholder|todo|\$\{|<.*>|\[REDACTED\])"
)


class OutboundEventError(ValueError):
    """Structured error raised by outbound event validation and storage helpers."""

    def __init__(self, message: str, *, code: str = "invalid_request", status: int = 400):
        super().__init__(message)
        self.message = str(message)
        self.code = str(code)
        self.status = int(status)


class CallbackValidationError(OutboundEventError):
    """Raised when a callback URL or callback registration violates loopback/security rules."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "non_loopback_callback_rejected",
        status: int = 400,
    ):
        super().__init__(message, code=code, status=status)


def redact_text(text: str) -> str:
    """Redact high-confidence secrets, auth headers, and URL credentials from a string."""
    s = str(text)
    if not s:
        return s
    for pat, label in _SECRET_PATTERNS:
        s = pat.sub(f"[REDACTED:{label}]", s)
    s = _AUTH_HEADER_VALUE_RE.sub(r"\1" + _REDACT_MASK, s)
    s = _URL_CREDS_RE.sub(r"\1" + _REDACT_MASK + "@", s)

    def _replace_assign(match: re.Match[str]) -> str:
        val = match.group(3)
        if _PLACEHOLDER_RE.match(val):
            return match.group(0)
        return match.group(1) + match.group(2) + _REDACT_MASK

    s = _CONFIG_ASSIGNMENT_RE.sub(_replace_assign, s)
    return s


def redact_payload(value: Any, *, _depth: int = 0) -> Any:
    """Recursively redact sensitive keys and high-confidence secrets while ensuring JSON safety."""
    if _depth > 16:
        return "[TRUNCATED]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        named_secret = bool(_SENSITIVE_KEY_RE.search(str(value.get("name", ""))))
        out: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            k = str(raw_k)
            if _SENSITIVE_KEY_RE.search(k) or (
                named_secret and k in {"value", "result", "evaluateName"}
            ):
                out[k] = _REDACT_MASK
            else:
                out[k] = redact_payload(raw_v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [redact_payload(item, _depth=_depth + 1) for item in value]
    return redact_text(str(value))


def _normalize_event_type(event_type: Any) -> str:
    if not isinstance(event_type, str):
        raise OutboundEventError("Event type must be a string", code="invalid_event_type")
    cleaned = event_type.strip()
    if not cleaned or len(cleaned) > MAX_EVENT_TYPE_LENGTH or not _EVENT_TYPE_RE.fullmatch(cleaned):
        raise OutboundEventError(f"Invalid event type: {event_type!r}", code="invalid_event_type")
    return cleaned


def _normalize_optional_session_id(session_id: Any) -> str | None:
    if session_id is None:
        return None
    s = str(session_id).strip()
    return s or None


def _normalize_type_filter(types: Any) -> frozenset[str] | None:
    if types is None:
        return None
    if isinstance(types, str):
        raw_items = [part.strip() for part in types.split(",") if part.strip()]
    elif isinstance(types, (list, tuple, set, frozenset)):
        raw_items = []
        for item in types:
            if not isinstance(item, str):
                raise OutboundEventError(
                    "Event type filter entries must be strings",
                    code="invalid_event_type",
                )
            for piece in item.split(","):
                piece = piece.strip()
                if piece:
                    raw_items.append(piece)
    else:
        raise OutboundEventError(
            "Event type filter must be a comma-separated string or list of strings",
            code="invalid_event_type",
        )
    if not raw_items:
        return None
    return frozenset(_normalize_event_type(t) for t in raw_items)


def format_sse_event(event: dict[str, Any]) -> bytes:
    """Format an event dict into a standard SSE wire frame (`id:`, `event:`, `data:`)."""
    raw_id = event.get("id", "")
    safe_id = re.sub(r"[\r\n]+", "", str(raw_id))
    raw_type = event.get("type", "message")
    safe_type = re.sub(r"[\r\n]+", "", str(raw_type)) or "message"
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    frame = f"id: {safe_id}\nevent: {safe_type}\ndata: {data}\n\n"
    return frame.encode("utf-8")


def format_sse_keepalive(comment: str = "keepalive") -> bytes:
    """Format an SSE keepalive comment frame (`: keepalive\\n\\n`)."""
    safe = re.sub(r"[\r\n]+", " ", str(comment or "keepalive")).strip() or "keepalive"
    return f": {safe}\n\n".encode("utf-8")


def compute_callback_signature(secret: str, body: bytes) -> str:
    """Compute HMAC-SHA256 webhook signature header value (`sha256=<hex>`)."""
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_callback_signature(secret: str, body: bytes, signature: str) -> bool:
    """Constant-time verification of `X-Modot-Signature` HMAC-SHA256 header."""
    if not isinstance(secret, str) or not secret or not isinstance(signature, str):
        return False
    expected = compute_callback_signature(secret, body)
    return hmac.compare_digest(expected, signature.strip())


def _is_loopback_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_v4_mapped: bool = False) -> bool:
    if ip_obj.is_unspecified:
        return False
    if allow_v4_mapped and isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        mapped = ip_obj.ipv4_mapped
        return bool(mapped.is_loopback and not mapped.is_unspecified)
    return bool(ip_obj.is_loopback)


def validate_loopback_callback_url(url: Any, *, resolve_dns: bool = True) -> str:
    return _checked_callback_target(url, resolve_dns=resolve_dns)[0]


def _checked_callback_target(url: Any, *, resolve_dns: bool = True) -> tuple[str, list[str]]:
    """Strictly validate that a callback URL targets loopback only.

    Rules:
    - Scheme MUST be `http` or `https`.
    - No embedded URL credentials (`user:pass@` or `@` in netloc), no control characters, no fragments.
    - Host MUST be a strict loopback IP literal (`127.0.0.0/8`, `::1` where `ip.is_loopback` is True)
      OR `localhost` resolving strictly via `socket.getaddrinfo` to loopback addresses only.
    - Strictly rejects `0.0.0.0`, `::`, private/LAN ranges (`10.x`, `172.16-31.x`, `192.168.x`),
      link-local/cloud metadata (`169.254.169.254`), public domains/IPs, non-http(s) schemes,
      obfuscated IP notations (`0x7f000001`, `2130706433`, `127.1`), and non-loopback DNS results.
    """
    if not isinstance(url, str):
        raise CallbackValidationError("Callback URL must be a string")
    cleaned = url.strip()
    if not cleaned:
        raise CallbackValidationError("Callback URL is required")
    if len(cleaned) > MAX_URL_LENGTH:
        raise CallbackValidationError("Callback URL exceeds maximum length")
    if any(ord(ch) < 33 or ord(ch) == 127 for ch in cleaned):
        raise CallbackValidationError("Callback URL contains illegal whitespace or control characters")

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as exc:
        raise CallbackValidationError("Invalid callback URL") from exc
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise CallbackValidationError(f"Callback URL scheme must be http or https, got {scheme!r}")
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise CallbackValidationError("Callback URL must not contain embedded credentials")
    if parsed.fragment:
        raise CallbackValidationError("Callback URL must not contain a fragment")

    try:
        port = parsed.port
    except ValueError as exc:
        raise CallbackValidationError("Callback URL has an invalid port") from exc
    if port is not None and (port < 1 or port > 65535):
        raise CallbackValidationError("Callback URL port out of range")

    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise CallbackValidationError("Callback URL is missing a host")
    if "%" in host:
        raise CallbackValidationError("Callback URL host must not include an IPv6 zone identifier")

    is_ip_literal = False
    try:
        ip_obj = ipaddress.ip_address(host)
        is_ip_literal = True
    except ValueError:
        ip_obj = None

    if is_ip_literal and ip_obj is not None:
        if not _is_loopback_ip(ip_obj, allow_v4_mapped=False):
            raise CallbackValidationError(f"Non-loopback callback IP address rejected: {host}")
        return cleaned, [str(ip_obj)]

    if host != "localhost":
        raise CallbackValidationError(f"Non-loopback callback host rejected: {host}")

    addresses = []
    if resolve_dns:
        target_port = port or (443 if scheme == "https" else 80)
        try:
            addr_infos = socket.getaddrinfo(host, target_port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise CallbackValidationError(f"Callback host failed DNS resolution: {host}") from exc
        if not addr_infos:
            raise CallbackValidationError(f"Callback host resolved to no addresses: {host}")
        for info in addr_infos:
            sockaddr = info[4]
            raw_addr = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(raw_addr)
            except ValueError as exc:
                raise CallbackValidationError(f"Invalid resolved address for callback host: {raw_addr}") from exc
            if not _is_loopback_ip(resolved_ip, allow_v4_mapped=True):
                raise CallbackValidationError(
                    f"Callback host {host} resolved to non-loopback address {raw_addr}"
                )
            addresses.append(str(resolved_ip))

    return cleaned, addresses


def _post_callback(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    """Connect only to the checked addresses. Keep the original HTTP Host and TLS identity."""
    safe_url, addresses = _checked_callback_target(url)
    parsed = urllib.parse.urlsplit(safe_url)
    tls = parsed.scheme == "https"
    port = parsed.port or (443 if tls else 80)
    host = parsed.hostname
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        for index, address in enumerate(addresses):
            try:
                conn.sock = socket.create_connection((address, port), timeout)
                break
            except OSError:
                if index + 1 == len(addresses):
                    raise
        if tls:
            import ssl
            conn.sock = ssl.create_default_context().wrap_socket(conn.sock, server_hostname=host)
        # http.client does not consult proxy settings or follow Location headers.
        headers["Host"] = parsed.netloc
        target = urllib.parse.urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        conn.request("POST", target, body, headers)
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(safe_url, response.status, response.reason, response.headers, None)
            return response.status
    finally:
        conn.close()


class EventSubscription:
    """Gapless event subscription combining bounded replay snapshot + live event queue."""

    def __init__(
        self,
        bus: "OutboundEventBus",
        *,
        replay_events: list[dict[str, Any]],
        session_id: str | None = None,
        types: frozenset[str] | None = None,
        queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
    ):
        self._bus = bus
        self._replay: collections.deque[dict[str, Any]] = collections.deque(replay_events)
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=max(16, int(queue_size)))
        self.session_id = session_id
        self.types = types
        self._closed = threading.Event()
        self._last_delivered_id = 0
        self._overflow = 0
        self.dropped = 0

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def matches(self, event: dict[str, Any]) -> bool:
        if self.session_id is not None and event.get("sessionId") != self.session_id:
            return False
        if self.types is not None and event.get("type") not in self.types:
            return False
        return True

    def _enqueue_live(self, event: dict[str, Any]) -> None:
        if self._closed.is_set():
            return
        if self._overflow:
            self._overflow += 1
            return
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # Don't let newer events advance the consumer cursor past this gap.
            self._overflow = 1

    def _signal_close(self) -> None:
        self._closed.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def next(self, timeout: float | None = DEFAULT_SSE_KEEPALIVE_SEC) -> tuple[str, dict[str, Any] | None]:
        """Return `("event", dict)`, `("timeout", None)`, or `("closed", None)`."""
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        while True:
            if self._replay:
                ev = self._replay.popleft()
                ev_id = int(ev.get("id") or 0)
                if ev_id > self._last_delivered_id:
                    self._last_delivered_id = ev_id
                    return "event", ev
                continue
            if self._closed.is_set():
                return "closed", None
            if self._overflow and self._queue.empty():
                with self._bus._lock:
                    self._replay.extend(
                        deepcopy(ev) for ev in self._bus._buffer
                        if ev["id"] > self._last_delivered_id and self.matches(ev)
                    )
                    self.dropped += self._overflow - len(self._replay)
                    self._overflow = 0
                continue
            if deadline is None:
                wait_sec = None
            else:
                wait_sec = deadline - time.monotonic()
                if wait_sec <= 0:
                    return "timeout", None
            try:
                item = self._queue.get(timeout=wait_sec)
            except queue.Empty:
                return ("closed", None) if self._closed.is_set() else ("timeout", None)
            if item is None:
                self._closed.set()
                return "closed", None
            ev_id = int(item.get("id") or 0)
            if ev_id <= self._last_delivered_id:
                continue
            self._last_delivered_id = ev_id
            return "event", item

    def close(self) -> None:
        self._bus._unsubscribe(self)
        self._signal_close()

    def __enter__(self) -> "EventSubscription":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class OutboundEventBus:
    """Thread-safe monotonic event bus with bounded replay buffer and async loopback callbacks."""

    def __init__(
        self,
        *,
        max_buffer: int = DEFAULT_BUFFER_SIZE,
        subscriber_queue_size: int = DEFAULT_SUBSCRIBER_QUEUE_SIZE,
        callback_queue_size: int = DEFAULT_CALLBACK_QUEUE_SIZE,
        callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT_SEC,
        max_callbacks: int = DEFAULT_MAX_CALLBACKS,
    ):
        self._lock = threading.RLock()
        self._seq = 0
        self._max_buffer = max(1, int(max_buffer))
        self._subscriber_queue_size = max(16, int(subscriber_queue_size))
        self._callback_queue_size = max(16, int(callback_queue_size))
        self._callback_timeout = max(0.1, float(callback_timeout))
        self._max_callbacks = max(1, int(max_callbacks))
        self._buffer: collections.deque[dict[str, Any]] = collections.deque(maxlen=self._max_buffer)
        self._subscribers: set[EventSubscription] = set()
        self._callbacks: dict[str, dict[str, Any]] = {}
        self._delivery_queue: queue.Queue[tuple[dict[str, Any], dict[str, Any]] | None] = queue.Queue(
            maxsize=self._callback_queue_size
        )
        self._dispatcher_thread: threading.Thread | None = None
        self._dispatcher_stop = threading.Event()
        self._callback_dropped = 0

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._seq

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def has_callbacks(self) -> bool:
        with self._lock:
            return bool(self._callbacks)

    def has_consumers(self) -> bool:
        with self._lock:
            return bool(self._subscribers or self._callbacks)

    def publish(
        self,
        event_type: str,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
        ts: float | None = None,
    ) -> dict[str, Any]:
        """Publish an event atomically to the ring buffer, live subscribers, and async callback queue."""
        clean_type = _normalize_event_type(event_type)
        clean_session = _normalize_optional_session_id(session_id)
        clean_run = _normalize_optional_session_id(run_id)
        raw_payload = payload if isinstance(payload, dict) else ({} if payload is None else {"value": payload})
        safe_payload = redact_payload(raw_payload)
        timestamp = float(time.time() if ts is None else ts)

        matched_callbacks: list[dict[str, Any]] = []
        with self._lock:
            self._seq += 1
            event: dict[str, Any] = {
                "id": self._seq,
                "type": clean_type,
                "ts": timestamp,
                "sessionId": clean_session,
                "runId": clean_run,
                "payload": safe_payload,
            }
            self._buffer.append(event)
            for sub in list(self._subscribers):
                if sub.closed:
                    self._subscribers.discard(sub)
                    continue
                if sub.matches(event):
                    sub._enqueue_live(deepcopy(event))
            for cb in self._callbacks.values():
                if self._callback_matches(cb, event):
                    matched_callbacks.append(dict(cb))
            if matched_callbacks:
                self._ensure_dispatcher_locked()

        for cb in matched_callbacks:
            try:
                self._delivery_queue.put_nowait((cb, deepcopy(event)))
            except queue.Full:
                with self._lock:
                    self._callback_dropped += 1
        return deepcopy(event)

    def subscribe(
        self,
        *,
        last_event_id: int | str | None = None,
        session_id: str | None = None,
        types: Any = None,
    ) -> EventSubscription:
        """Atomically snapshot missed buffered events (`id > last_event_id`) and attach live queue."""
        parsed_last_id: int | None = None
        if last_event_id is not None and str(last_event_id).strip() != "":
            try:
                parsed_last_id = int(str(last_event_id).strip())
            except ValueError as exc:
                raise OutboundEventError(
                    f"Invalid last_event_id: {last_event_id!r}",
                    code="invalid_last_event_id",
                ) from exc
            if parsed_last_id < 0:
                raise OutboundEventError(
                    "last_event_id must be a non-negative integer",
                    code="invalid_last_event_id",
                )

        clean_session = _normalize_optional_session_id(session_id)
        clean_types = _normalize_type_filter(types)

        with self._lock:
            replay: list[dict[str, Any]] = []
            if parsed_last_id is not None:
                for ev in self._buffer:
                    if int(ev["id"]) <= parsed_last_id:
                        continue
                    if clean_session is not None and ev.get("sessionId") != clean_session:
                        continue
                    if clean_types is not None and ev.get("type") not in clean_types:
                        continue
                    replay.append(deepcopy(ev))
            sub = EventSubscription(
                self,
                replay_events=replay,
                session_id=clean_session,
                types=clean_types,
                queue_size=self._subscriber_queue_size,
            )
            self._subscribers.add(sub)
            return sub

    def _unsubscribe(self, sub: EventSubscription) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def close_subscribers(self) -> int:
        """Wake and close all active SSE subscriber streams cleanly."""
        with self._lock:
            subs = list(self._subscribers)
            self._subscribers.clear()
        for sub in subs:
            sub._signal_close()
        return len(subs)

    def _callback_matches(self, cb: dict[str, Any], event: dict[str, Any]) -> bool:
        cb_session = cb.get("sessionId")
        if cb_session is not None and event.get("sessionId") != cb_session:
            return False
        cb_types = cb.get("_typeSet")
        if cb_types is not None and event.get("type") not in cb_types:
            return False
        return True

    def _public_callback(self, cb: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": cb["id"],
            "url": cb["url"],
            "types": list(cb["types"]) if cb["types"] is not None else None,
            "sessionId": cb["sessionId"],
            "hasSecret": bool(cb.get("secret")),
            "createdAt": cb["createdAt"],
            "deliveredCount": int(cb.get("deliveredCount", 0)),
            "failedCount": int(cb.get("failedCount", 0)),
            "lastStatus": cb.get("lastStatus"),
            "lastError": cb.get("lastError"),
            "lastDeliveredAt": cb.get("lastDeliveredAt"),
        }

    def register_callback(
        self,
        url: Any,
        *,
        types: Any = None,
        session_id: str | None = None,
        secret: str | None = None,
        callback_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate loopback-only URL and register an async outbound event callback."""
        clean_url = validate_loopback_callback_url(url)
        clean_types = _normalize_type_filter(types)
        clean_session = _normalize_optional_session_id(session_id)

        clean_secret: str | None = None
        if secret is not None:
            if not isinstance(secret, str):
                raise OutboundEventError("Callback secret must be a string", code="invalid_callback")
            if len(secret) > MAX_SECRET_LENGTH:
                raise OutboundEventError("Callback secret exceeds maximum length", code="invalid_callback")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in secret):
                raise OutboundEventError("Callback secret contains control characters", code="invalid_callback")
            clean_secret = secret if secret else None

        if callback_id is not None:
            if not isinstance(callback_id, str) or not _CALLBACK_ID_RE.fullmatch(callback_id.strip()):
                raise OutboundEventError("Invalid callback id", code="invalid_callback")
            cid = callback_id.strip()
        else:
            cid = "cb_" + uuid.uuid4().hex[:16]

        with self._lock:
            if cid not in self._callbacks and len(self._callbacks) >= self._max_callbacks:
                raise OutboundEventError(
                    f"Maximum registered callbacks ({self._max_callbacks}) reached",
                    code="callback_limit_reached",
                    status=409,
                )
            record = {
                "id": cid,
                "url": clean_url,
                "types": sorted(clean_types) if clean_types is not None else None,
                "_typeSet": clean_types,
                "sessionId": clean_session,
                "secret": clean_secret,
                "createdAt": time.time(),
                "deliveredCount": 0,
                "failedCount": 0,
                "lastStatus": None,
                "lastError": None,
                "lastDeliveredAt": None,
            }
            self._callbacks[cid] = record
            self._ensure_dispatcher_locked()
            return self._public_callback(record)

    def list_callbacks(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_callback(cb) for cb in self._callbacks.values()]

    def get_callback(self, callback_id: str) -> dict[str, Any] | None:
        with self._lock:
            cb = self._callbacks.get(str(callback_id or "").strip())
            return self._public_callback(cb) if cb is not None else None

    def delete_callback(self, callback_id: str) -> bool:
        cid = str(callback_id or "").strip()
        with self._lock:
            return self._callbacks.pop(cid, None) is not None

    def _ensure_dispatcher_locked(self) -> None:
        if self._dispatcher_thread is not None and self._dispatcher_thread.is_alive():
            return
        self._dispatcher_stop.clear()
        thread = threading.Thread(
            target=self._dispatcher_loop,
            daemon=True,
            name="outbound-event-callbacks",
        )
        self._dispatcher_thread = thread
        thread.start()

    def _deliver_one(self, cb: dict[str, Any], event: dict[str, Any]) -> None:
        cid = cb["id"]
        try:
            body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers = {
                "Content-Type": "application/json; charset=utf-8",
                "X-Modot-Event-Id": str(event.get("id", "")),
                "X-Modot-Event-Type": str(event.get("type", "")),
                "X-Modot-Callback-Id": cid,
            }
            secret = cb.get("secret")
            if secret:
                headers["X-Modot-Signature"] = compute_callback_signature(secret, body)
            status = _post_callback(cb["url"], body, headers, self._callback_timeout)
            with self._lock:
                rec = self._callbacks.get(cid)
                if rec is not None:
                    rec["deliveredCount"] = int(rec.get("deliveredCount", 0)) + 1
                    rec["lastStatus"] = status
                    rec["lastError"] = None
                    rec["lastDeliveredAt"] = time.time()
        except urllib.error.HTTPError as exc:
            with self._lock:
                rec = self._callbacks.get(cid)
                if rec is not None:
                    rec["failedCount"] = int(rec.get("failedCount", 0)) + 1
                    rec["lastStatus"] = int(getattr(exc, "code", 0) or 0)
                    rec["lastError"] = f"HTTP {exc.code}"
        except Exception as exc:
            with self._lock:
                rec = self._callbacks.get(cid)
                if rec is not None:
                    rec["failedCount"] = int(rec.get("failedCount", 0)) + 1
                    rec["lastStatus"] = None
                    rec["lastError"] = f"{type(exc).__name__}: {str(exc)[:200]}"

    def _dispatcher_loop(self) -> None:
        while not self._dispatcher_stop.is_set():
            try:
                item = self._delivery_queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if item is None:
                break
            cb, event = item
            try:
                self._deliver_one(cb, event)
            except Exception:
                pass

    def stop_dispatcher(self, timeout: float = 1.5) -> None:
        """Stop the background callback dispatcher thread cleanly."""
        with self._lock:
            thread = self._dispatcher_thread
            self._dispatcher_stop.set()
        if thread is None:
            return
        try:
            self._delivery_queue.put_nowait(None)
        except queue.Full:
            try:
                self._delivery_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._delivery_queue.put_nowait(None)
            except queue.Full:
                pass
        if thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=max(0.05, float(timeout)))
        with self._lock:
            if self._dispatcher_thread is thread and not thread.is_alive():
                self._dispatcher_thread = None

    def shutdown(self, timeout: float = 1.5) -> None:
        """Close all SSE subscribers and stop the callback dispatcher cleanly."""
        self.close_subscribers()
        self.stop_dispatcher(timeout=timeout)

    def reset(self) -> None:
        """Reset all bus state cleanly (primarily for isolated tests)."""
        self.shutdown(timeout=1.5)
        with self._lock:
            self._seq = 0
            self._buffer.clear()
            self._callbacks.clear()
            self._callback_dropped = 0
            while True:
                try:
                    self._delivery_queue.get_nowait()
                except queue.Empty:
                    break


# ---------------------------------------------------------------------------
# Non-Chat Per-Session `host-context` Slot
# ---------------------------------------------------------------------------

_HOST_CONTEXT_LOCK = threading.RLock()


def default_data_root() -> Path:
    """Resolve the active writable data root dynamically."""
    env = (os.environ.get("HARNESS_DATA") or "").strip()
    if env:
        return Path(env)
    paths_mod = sys.modules.get("loop.paths")
    if paths_mod is not None and callable(getattr(paths_mod, "data_root", None)):
        try:
            return Path(paths_mod.data_root())
        except Exception:
            pass
    return Path(__file__).resolve().parent.parent


def validate_session_id(session_id: Any) -> str:
    """Validate and return a safe session identifier (strictly forbidding path traversal)."""
    if not isinstance(session_id, str):
        raise OutboundEventError("sessionId must be a string", code="invalid_session_id")
    cleaned = session_id.strip()
    if not cleaned or cleaned in {".", ".."} or ".." in cleaned or not _SESSION_ID_RE.fullmatch(cleaned):
        raise OutboundEventError(f"Invalid sessionId: {session_id!r}", code="invalid_session_id")
    return cleaned


def host_context_dir(data_root: Path | str | None = None) -> Path:
    root = Path(data_root) if data_root is not None else default_data_root()
    return root / "host-context"


def host_context_path(session_id: str, *, data_root: Path | str | None = None) -> Path:
    safe_id = validate_session_id(session_id)
    directory = host_context_dir(data_root)
    base = directory.parent.resolve() / directory.name
    target = base / f"{safe_id}.json"
    if base.resolve() != base or target.resolve() != target:
        raise OutboundEventError("Invalid host-context path", code="invalid_session_id")
    return target


def _atomic_write_json(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".host-ctx-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(raw)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        deadline = time.monotonic() + 1.0
        while True:
            try:
                os.replace(tmp_name, str(path))
                break
            except PermissionError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_host_context_record(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _normalize_host_context_input(entries_or_dict: Any, *, merge: bool = False) -> tuple[dict[str, Any], list[Any], bool]:
    if isinstance(entries_or_dict, list):
        return {}, deepcopy(entries_or_dict), bool(merge)
    if not isinstance(entries_or_dict, dict):
        raise OutboundEventError(
            "host-context payload must be a JSON object or array of entries",
            code="invalid_host_context",
        )
    keys = set(entries_or_dict.keys())
    is_envelope = (
        bool(keys)
        and keys <= {"context", "entries", "merge"}
        and ("context" in entries_or_dict or "entries" in entries_or_dict)
        and ("context" not in entries_or_dict or isinstance(entries_or_dict["context"], dict))
        and ("entries" not in entries_or_dict or isinstance(entries_or_dict["entries"], list))
        and ("merge" not in entries_or_dict or isinstance(entries_or_dict["merge"], bool))
    )
    if is_envelope:
        ctx = deepcopy(entries_or_dict.get("context") or {})
        entries = deepcopy(entries_or_dict.get("entries") or [])
        eff_merge = bool(merge or entries_or_dict.get("merge", False))
        return ctx, entries, eff_merge
    return deepcopy(entries_or_dict), [], bool(merge)


def get_host_context(
    session_id: str,
    *,
    data_root: Path | str | None = None,
) -> dict[str, Any]:
    """Read the per-session non-chat host-context slot (never reads or touches chat history)."""
    safe_id = validate_session_id(session_id)
    path = host_context_path(safe_id, data_root=data_root)
    with _HOST_CONTEXT_LOCK:
        rec = _read_host_context_record(path)
    if rec is None:
        return {
            "sessionId": safe_id,
            "exists": False,
            "revision": 0,
            "updatedAt": None,
            "context": {},
            "entries": [],
        }
    return {
        "sessionId": safe_id,
        "exists": True,
        "revision": int(rec.get("revision") or 1),
        "updatedAt": rec.get("updatedAt"),
        "context": deepcopy(rec.get("context")) if isinstance(rec.get("context"), dict) else {},
        "entries": deepcopy(rec.get("entries")) if isinstance(rec.get("entries"), list) else [],
    }


def set_host_context(
    session_id: str,
    entries_or_dict: dict[str, Any] | list[Any],
    *,
    data_root: Path | str | None = None,
    merge: bool = False,
    bus: OutboundEventBus | None = None,
    emit_event: bool = False,
) -> dict[str, Any]:
    """Persist per-session structured host-context strictly outside conversation transcripts."""
    safe_id = validate_session_id(session_id)
    new_ctx, new_entries, eff_merge = _normalize_host_context_input(entries_or_dict, merge=merge)
    path = host_context_path(safe_id, data_root=data_root)

    with _HOST_CONTEXT_LOCK:
        existing = _read_host_context_record(path)
        prev_rev = int(existing.get("revision") or 0) if isinstance(existing, dict) else 0
        if eff_merge and isinstance(existing, dict):
            merged_ctx = dict(existing.get("context") or {}) if isinstance(existing.get("context"), dict) else {}
            merged_ctx.update(new_ctx)
            final_ctx = merged_ctx
            final_entries = new_entries if new_entries else (
                list(existing.get("entries") or []) if isinstance(existing.get("entries"), list) else []
            )
        else:
            final_ctx = new_ctx
            final_entries = new_entries

        record = {
            "version": 1,
            "sessionId": safe_id,
            "revision": prev_rev + 1,
            "updatedAt": time.time(),
            "context": final_ctx,
            "entries": final_entries,
        }
        try:
            encoded = json.dumps(record, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise OutboundEventError(
                f"host-context must be valid JSON: {exc}",
                code="invalid_host_context",
            ) from exc
        if len(encoded) > MAX_HOST_CONTEXT_BYTES:
            raise OutboundEventError(
                f"host-context exceeds maximum size ({MAX_HOST_CONTEXT_BYTES} bytes)",
                code="host_context_too_large",
                status=413,
            )
        _atomic_write_json(path, record)

    result = {
        "sessionId": safe_id,
        "exists": True,
        "revision": record["revision"],
        "updatedAt": record["updatedAt"],
        "context": deepcopy(final_ctx),
        "entries": deepcopy(final_entries),
    }
    if emit_event:
        target_bus = bus if bus is not None else get_event_bus()
        target_bus.publish(
            "host_context.updated",
            session_id=safe_id,
            payload={
                "action": "updated",
                "revision": record["revision"],
                "keys": sorted(str(k) for k in final_ctx.keys()),
                "entryCount": len(final_entries),
            },
        )
    return result


def clear_host_context(
    session_id: str,
    *,
    data_root: Path | str | None = None,
    bus: OutboundEventBus | None = None,
    emit_event: bool = False,
) -> dict[str, Any]:
    """Delete per-session host-context file if present."""
    safe_id = validate_session_id(session_id)
    path = host_context_path(safe_id, data_root=data_root)
    existed = False
    with _HOST_CONTEXT_LOCK:
        if path.is_file():
            existed = True
            try:
                path.unlink()
            except FileNotFoundError:
                existed = False
    if emit_event:
        target_bus = bus if bus is not None else get_event_bus()
        target_bus.publish(
            "host_context.updated",
            session_id=safe_id,
            payload={
                "action": "cleared",
                "cleared": existed,
            },
        )
    return {
        "sessionId": safe_id,
        "cleared": existed,
        "exists": False,
        "revision": 0,
        "updatedAt": None,
        "context": {},
        "entries": [],
    }


# ---------------------------------------------------------------------------
# Cross-Process Pending-Approval Bridge (Read-Only, Short-Lived SQLite Handles)
# ---------------------------------------------------------------------------

class _ApprovalBridgeState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seen_ids: set[str] = set()
        self._last_sig: dict[str, tuple[int, int, int, int]] = {}

    def mark_seen(self, request_id: str) -> None:
        rid = str(request_id or "").strip()
        if not rid:
            return
        with self._lock:
            self._seen_ids.add(rid)

    def reset(self) -> None:
        with self._lock:
            self._seen_ids.clear()
            self._last_sig.clear()

    def poll(self, data_root: Path | str | None, bus: OutboundEventBus) -> list[dict[str, Any]]:
        """Check `approvals.sqlite3` (only when stat changed) and publish new pending approvals."""
        root = Path(data_root) if data_root is not None else default_data_root()
        db_path = root / "runs" / "workbench" / "security" / "approvals.sqlite3"
        try:
            st = db_path.stat()
        except OSError:
            return []
        wal_path = Path(str(db_path) + "-wal")
        try:
            wst = wal_path.stat()
            wal_sig = (wst.st_mtime_ns, wst.st_size)
        except OSError:
            wal_sig = (0, 0)
        sig = (st.st_mtime_ns, st.st_size, wal_sig[0], wal_sig[1])
        key = str(db_path)

        with self._lock:
            if self._last_sig.get(key) == sig:
                return []
            self._last_sig[key] = sig

        rows: list[dict[str, Any]] = []
        now = time.time()
        conn = None
        try:
            uri = db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(uri, uri=True, timeout=0.5)
            cur = conn.execute("SELECT id, data FROM requests")
            for req_id, raw_data in cur.fetchall():
                try:
                    row = json.loads(raw_data)
                except (TypeError, ValueError):
                    continue
                if not isinstance(row, dict) or row.get("state") != "pending":
                    continue
                exp = row.get("expiresAt")
                if exp is not None:
                    try:
                        if float(exp) <= now:
                            continue
                    except (TypeError, ValueError):
                        pass
                rows.append(row)
        except (sqlite3.Error, OSError):
            return []
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

        published: list[dict[str, Any]] = []
        new_rows: list[dict[str, Any]] = []
        with self._lock:
            for row in rows:
                rid = str(row.get("id") or "").strip()
                if not rid or rid in self._seen_ids:
                    continue
                self._seen_ids.add(rid)
                new_rows.append(row)

        for row in new_rows:
            ev = bus.publish(
                "approval.requested",
                session_id=row.get("sessionId"),
                run_id=row.get("runId"),
                payload={
                    "requestId": row.get("id"),
                    "mode": row.get("mode"),
                    "action": row.get("action"),
                    "reason": row.get("reason"),
                    "fingerprint": row.get("fingerprint"),
                    "expiresAt": row.get("expiresAt"),
                },
            )
            published.append(ev)
        return published


_APPROVAL_BRIDGE = _ApprovalBridgeState()


def mark_approval_seen(request_id: str) -> None:
    _APPROVAL_BRIDGE.mark_seen(request_id)


def poll_pending_approvals(
    data_root: Path | str | None = None,
    *,
    bus: OutboundEventBus | None = None,
) -> list[dict[str, Any]]:
    return _APPROVAL_BRIDGE.poll(data_root, bus if bus is not None else get_event_bus())


def reset_approval_bridge() -> None:
    _APPROVAL_BRIDGE.reset()


# ---------------------------------------------------------------------------
# Process-Wide Singleton Event Bus & Module Convenience API
# ---------------------------------------------------------------------------

_DEFAULT_BUS_LOCK = threading.Lock()
_DEFAULT_BUS: OutboundEventBus | None = None


def get_event_bus() -> OutboundEventBus:
    global _DEFAULT_BUS
    if _DEFAULT_BUS is not None:
        return _DEFAULT_BUS
    with _DEFAULT_BUS_LOCK:
        if _DEFAULT_BUS is None:
            _DEFAULT_BUS = OutboundEventBus()
        return _DEFAULT_BUS


def publish(
    event_type: str,
    *,
    session_id: str | None = None,
    run_id: str | None = None,
    payload: dict[str, Any] | None = None,
    ts: float | None = None,
) -> dict[str, Any]:
    return get_event_bus().publish(
        event_type,
        session_id=session_id,
        run_id=run_id,
        payload=payload,
        ts=ts,
    )


def subscribe(
    *,
    last_event_id: int | str | None = None,
    session_id: str | None = None,
    types: Any = None,
) -> EventSubscription:
    return get_event_bus().subscribe(
        last_event_id=last_event_id,
        session_id=session_id,
        types=types,
    )


def register_callback(
    url: Any,
    *,
    types: Any = None,
    session_id: str | None = None,
    secret: str | None = None,
    callback_id: str | None = None,
) -> dict[str, Any]:
    return get_event_bus().register_callback(
        url,
        types=types,
        session_id=session_id,
        secret=secret,
        callback_id=callback_id,
    )


def list_callbacks() -> list[dict[str, Any]]:
    return get_event_bus().list_callbacks()


def delete_callback(callback_id: str) -> bool:
    return get_event_bus().delete_callback(callback_id)
