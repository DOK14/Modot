"""Streaming diagnostic spans. Business events and historical trace files are independent."""
from __future__ import annotations

import contextvars
from functools import wraps
import http.client
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import secrets
import sys
import threading
import time
from urllib.parse import urlsplit

from . import evidence_redaction as redaction, leaks


_AUTH = re.compile(r"(?ai)(\b(?:bearer|basic)\s+)[\w.~+/=-]+")
_INLINE = re.compile(
    r"""(?ai)(\b(?:api[_-]?key|token|(?:access|auth|refresh)[_-]?token|password|passwd|secret|private[_-]?key|authorization|cookie)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}]+)"""
)
_PATH = re.compile(r"(?i)(?:[a-z]:[\\/]+users[\\/]+|/(?:users|home)/)[^/\\\r\n]+")
_USERINFO = re.compile(r"(?i)(https?://)[^/\s@]+@")
_PAT = re.compile(r"(?a)\bgithub_pat_[a-zA-Z0-9_]{20,}")


def scrub(message, *, paths=True):
    """Redact after format interpolation and before truncation."""
    text = leaks.mask_adjacent_log_credentials(redaction.redact(str(message)))
    text = _AUTH.sub(r"\1" + redaction.MASK, text)
    text = _INLINE.sub(r"\1" + redaction.MASK, text)
    text = _PAT.sub(redaction.MASK, text)
    text = _USERINFO.sub(r"\1" + redaction.MASK + "@", text)
    return _PATH.sub("<home>", text) if paths else text


def _safe(value, depth=0):
    if depth >= 8:
        return "[omitted]"
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            name = scrub(key)
            if redaction.SENSITIVE.search(name) or name.lower() in {"cookie", "refresh_token", "set-cookie"}:
                out[name] = redaction.MASK
            else:
                out[name] = _safe(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_safe(item, depth + 1) for item in value]
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return scrub(value) if isinstance(value, str) else "[omitted]"


class _DiagnosticHandler(logging.Handler):
    def emit(self, record):
        try:
            message = scrub(self.format(record))
            if os.getenv("HARNESS_LOG_FORMAT", "").lower() == "json":
                current = _active.get()
                data = dict(timeMs=time.time_ns() // 1_000_000, level=record.levelname,
                            logger=scrub(record.name), message=message)
                if current:
                    data.update(traceId=current.recorder.trace_id, spanId=current.span_id)
                message = json.dumps(data, ensure_ascii=False)
            if sys.stderr is not None:
                sys.stderr.write(message + "\n")
                sys.stderr.flush()
        except Exception:
            # Never fall back to logging.handleError, which can echo the original args.
            pass


_log_lock = threading.Lock()


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger("modot." + name)
    with _log_lock:
        if not any(isinstance(h, _DiagnosticHandler) for h in logger.handlers):
            logger.addHandler(_DiagnosticHandler())
            logger.setLevel(logging.INFO)
            logger.propagate = False
    return logger


def otlp_target(endpoint: str):
    """Return direct, proxy-free destination or None. No DNS for local-only export."""
    try:
        url = urlsplit(endpoint)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or url.query or "%" in url.hostname):
            return None
        host = url.hostname
        if host.lower() == "localhost":
            host = "127.0.0.1"
        if os.getenv("HARNESS_OTLP_ALLOW_REMOTE") != "1" and not ipaddress.ip_address(host).is_loopback:
            return None
        path = url.path.rstrip("/")
        if not path.endswith("/v1/traces"):
            path += "/v1/traces"
        return url.scheme, host, url.port, path
    except (ValueError, TypeError, UnicodeError):
        return None


def _attribute(key, value):
    if isinstance(value, bool):
        wrapped = {"boolValue": value}
    elif isinstance(value, int) and -(1 << 63) <= value < (1 << 63):
        wrapped = {"intValue": str(value)}
    elif isinstance(value, float):
        wrapped = {"doubleValue": value}
    else:
        wrapped = {"stringValue": value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)}
    return {"key": key, "value": wrapped}


def otlp_payload(row):
    attr = dict(row["attributes"])
    for key in ("kind", "status", "retries", "cacheHit", "cacheReadTokens"):
        attr["modot." + key] = row[key]
    span = dict(
        traceId=row["traceId"], spanId=row["spanId"], name=row["name"], kind=1,
        startTimeUnixNano=str(row["startMs"] * 1_000_000),
        endTimeUnixNano=str(row["endMs"] * 1_000_000),
        status={"code": 1 if row["status"] in {"success", "completed", "ok"} else 2},
        attributes=[_attribute(k, v) for k, v in attr.items() if v is not None],
    )
    if row["parentSpanId"]:
        span["parentSpanId"] = row["parentSpanId"]
    return {"resourceSpans": [{
        "resource": {"attributes": [_attribute("service.name", "modot")]},
        "scopeSpans": [{"scope": {"name": "modot.loop"}, "spans": [span]}],
    }]}


class _Exporter:
    """One bounded daemon queue. A slow or unreachable collector never stalls a turn."""
    def __init__(self):
        self.queue = queue.Queue(maxsize=256)
        self.lock = threading.Lock()
        self.worker = None

    def submit(self, target, row):
        try:
            with self.lock:
                if not self.worker or not self.worker.is_alive():
                    self.worker = threading.Thread(target=self._run, name="modot-otlp", daemon=True)
                    self.worker.start()
            self.queue.put_nowait((target, row))
        except (queue.Full, RuntimeError, OSError):
            pass

    def _run(self):
        while True:
            target, row = self.queue.get()
            try:
                self._send(target, row)
            except Exception:
                pass
            finally:
                self.queue.task_done()

    @staticmethod
    def _send(target, row):
        scheme, host, port, path = target
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        conn = cls(host, port=port, timeout=2)
        try:
            body = json.dumps(otlp_payload(row), allow_nan=False).encode()
            conn.request("POST", path, body, {"Content-Type": "application/json"})
            conn.getresponse().close()  # intentionally never follow redirects
        finally:
            conn.close()


_exporter = _Exporter()
_active = contextvars.ContextVar("active_diagnostic_span", default=None)


def _nonnegative(value):
    try:
        return max(0, int(value))
    except (ValueError, TypeError, OverflowError):
        return 0


class _Span:
    def __init__(self, recorder, kind, name, attributes, parent):
        self.recorder = recorder
        self.span_id = secrets.token_hex(8)
        self.parent = parent
        self.kind = kind
        self.name = name
        self.attributes = attributes
        self.status = "ok"
        self.retries = 0
        self.cache_read = 0
        self.token = None

    def __enter__(self):
        self.start_ms = time.time_ns() // 1_000_000
        self.started = time.monotonic_ns()
        self.token = _active.set(self)
        self.recorder._write(self, None)
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.status = "error"
            self.attributes["exceptionType"] = exc_type.__name__
        self.finish()

    def finish(self):
        if self.token is None:
            return
        duration = max(0, (time.monotonic_ns() - self.started) // 1_000_000)
        _active.reset(self.token)
        self.token = None
        self.recorder._write(self, duration)

    def usage(self, reply):
        data = getattr(reply, "usage", None)
        if not isinstance(data, dict):
            return
        detail = data.get("prompt_tokens_details")
        self.cache_read = _nonnegative(data.get("prompt_cache_hit_tokens") or data.get("cache_read_input_tokens")
                                       or (detail.get("cached_tokens") if isinstance(detail, dict) else 0))
        for key, alt in (("prompt_tokens", "input_tokens"), ("completion_tokens", "output_tokens")):
            self.attributes[key] = _nonnegative(data.get(key, data.get(alt)))


class TraceRecorder:
    """Write one start and one terminal row per span, with identical IDs.

    Active parents use ContextVar within a thread. Worker entry explicitly inherits
    only the owning turn, without importing another thread's approval/stop state.
    """
    def __init__(self, path=None, *, trace_id=None):
        self.trace_id = trace_id if re.fullmatch("[0-9a-f]{32}", trace_id or "") and int(trace_id, 16) else secrets.token_hex(16)
        self.path = Path(path) if path else None
        self.target = otlp_target(os.environ.get("HARNESS_OTLP_ENDPOINT", ""))
        self.lock = threading.Lock()
        self.root = self.turn = None
        self.status = "ok"

    @classmethod
    def for_run(cls, session, trace_path, run_id):
        recorder = cls(trace_id=run_id)
        if trace_path:
            recorder.path = Path(str(trace_path) + ".spans.jsonl")
        elif getattr(session, "dir", None):
            recorder.path = Path(session.dir) / "observability" / (recorder.trace_id + ".jsonl")
        return recorder

    def _write(self, span, duration):
        if not self.path and not self.target:
            return
        try:
            row = dict(
                traceId=self.trace_id, spanId=span.span_id,
                parentSpanId=span.parent.span_id if span.parent else None,
                kind=scrub(span.kind), name=scrub(span.name), startMs=span.start_ms,
                endMs=span.start_ms + duration if duration is not None else None,
                durationMs=duration, status="started" if duration is None else scrub(span.status),
                retries=span.retries, cacheHit=span.cache_read > 0, cacheReadTokens=span.cache_read,
                attributes=_safe(redaction.redact(span.attributes)),
            )
            if self.path:
                try:
                    line = (json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8", "replace")
                    with self.lock:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        with self.path.open("ab") as stream:
                            stream.write(line)
                            stream.flush()
                except OSError:
                    pass
            if self.target and duration is not None:
                _exporter.submit(self.target, row)
        except Exception:
            # Diagnostics must never replace the original result or exception.
            pass

    def span(self, kind, name=None, **attributes):
        parent = _active.get()
        if not parent or parent.recorder is not self:
            parent = self.turn or self.root
        return _Span(self, kind, name or kind, attributes, parent)

    def begin(self):
        self.root = self.span("run").__enter__()

    def next_turn(self, number):
        if self.turn:
            self.turn.finish()
        self.turn = self.span("turn", turn=number).__enter__()

    def close(self):
        for span in (self.turn, self.root):
            if span:
                span.status = self.status
                span.finish()
        self.turn = self.root = None

    def record(self, kind, fields):
        # Use only operational metadata, never chat, tool arguments, reasoning, or screenshots.
        current = _active.get()
        if kind == "role_phase" and fields.get("role") == "executor" and fields.get("state") != "running":
            self.status = fields.get("state") or "ok"
        elif kind == "action" and current and current.recorder is self and current.kind == "tool_call":
            if fields.get("state") != "running":
                current.status = fields.get("state") or "ok"
        elif kind in {"tool_text_retry", "provider_no_stop", "model_output_continued"}:
            with self.span("retry", kind) as retry:
                retry.retries = _nonnegative(fields.get("attempt")) or 1
                if self.turn:
                    self.turn.retries += 1

    def model_request(self, fn):
        @wraps(fn)
        def invoke(*args, **kwargs):
            with self.span("model_call") as span:
                reply, outcome, retry = fn(*args, **kwargs)
                if retry or outcome is not None:
                    span.status = "retry" if retry else "interrupted"
                    span.retries += int(retry)
                span.usage(reply)
                return reply, outcome, retry
        return invoke

    def tool_job(self, fn):
        @wraps(fn)
        def execute(job, **kwargs):
            with self.span("tool_call", job["name"], actionId=job["action_id"]):
                return fn(job, **kwargs)
        return execute


def auxiliary_chat(purpose, provider, messages, tools, *, should_stop, retry=False):
    """A real summary or settlement request, nested in the calling context."""
    parent = _active.get()
    if not parent:
        return provider.chat(messages, tools, should_stop=should_stop)
    if retry:
        parent.retries += 1
        with parent.recorder.span("retry", purpose) as attempt:
            attempt.retries = 1
            return auxiliary_chat(purpose, provider, messages, tools, should_stop=should_stop)
    with parent.recorder.span("model_call", purpose) as span:
        reply = provider.chat(messages, tools, should_stop=should_stop)
        span.usage(reply)
        return reply


def trace_approval(fn):
    @wraps(fn)
    def authorize(action, *args, **kwargs):
        current = _active.get()
        if current is None:
            return fn(action, *args, **kwargs)
        name = action.get("kind") if isinstance(action, dict) else "action"
        with current.recorder.span("approval", name, humanOnly=bool(kwargs.get("human_only"))):
            return fn(action, *args, **kwargs)
    return authorize


def begin_compaction(role):
    current = _active.get()
    if current:
        return current.recorder.span("compaction", role=role).__enter__()


def finish_compaction(span):
    if span:
        span.__exit__(*sys.exc_info())


def trace_retry(fn):
    @wraps(fn)
    def wait(recovery, *args, **kwargs):
        current = _active.get()
        if not current:
            return fn(recovery, *args, **kwargs)
        current.retries += 1
        with current.recorder.span("retry", "provider_recovery") as span:
            span.retries = recovery.attempt + 1
            return fn(recovery, *args, **kwargs)
    return wait
