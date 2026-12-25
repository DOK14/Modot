"""Controlled single-file opaque media stream tickets and RFC 7233 Range streaming.

Never exposes the main X-Harness-Token in media URLs. Each ticket binds strictly to a
single already-authorized regular disk file, uses a 256-bit opaque token with an
in-memory thread-safe LRU cap and sliding TTL, and streams in bounded 256 KiB chunks.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime
import errno
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time
from typing import Any

from . import workbench as W
from .windows_paths import io_path, resolve_path


STREAM_PREFIX = "/api/v2/media/stream/"
STREAM_ROUTE_RE = re.compile(r"^/api/v2/media/stream/([A-Za-z0-9_-]{32,128})$")
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")

MAX_TICKETS = 128
TICKET_TTL_SEC = 1800
MAX_TICKET_LIFETIME_SEC = 4 * 3600
CHUNK_SIZE = 256 * 1024

VIDEO_MIME_BY_EXT: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".mkv": "video/x-matroska",
}
_SUPPORTED_VIDEO_MIMES = frozenset(VIDEO_MIME_BY_EXT.values())
_VALID_KINDS = frozenset({"linked-file", "artifact"})

_SOCKET_ABORT_WINERRORS = frozenset({10053, 10054, 10058, 232})
_SOCKET_ABORT_ERRNOS = frozenset(
    code
    for name in ("EPIPE", "ECONNRESET", "ECONNABORTED", "ESHUTDOWN")
    if (code := getattr(errno, name, None)) is not None
)
_DARWIN_SYSTEM_SYMLINKS = frozenset({"/var", "/tmp", "/etc"})


@dataclass
class StreamTicket:
    ticket: str
    path: Path
    mime: str
    conversation_id: str
    kind: str
    file_name: str
    size_bytes: int
    mtime_ns: int
    created_at: float
    expires_at: float
    artifact_id: str | None = None
    st_dev: int = 0
    st_ino: int = 0
    etag: str = ""
    max_expires_at: float = 0.0
    resource_id: str = ""
    project_id: str = ""


@dataclass(frozen=True)
class ByteRangeResult:
    status: int
    start: int
    end: int
    length: int
    total_size: int
    content_range: str | None


def match_stream_ticket(path: str) -> str | None:
    """Return the opaque ticket if path strictly matches /api/v2/media/stream/<ticket>."""
    if not isinstance(path, str):
        return None
    m = STREAM_ROUTE_RE.fullmatch(path)
    return m.group(1) if m else None


def video_mime_for_path(path: Path | str, *, explicit_mime: str | None = None) -> str | None:
    """Return mapped MIME type for supported video extensions, or None if unsupported."""
    ext = Path(path).suffix.lower()
    if ext in VIDEO_MIME_BY_EXT:
        return VIDEO_MIME_BY_EXT[ext]
    if not ext and explicit_mime in _SUPPORTED_VIDEO_MIMES:
        return explicit_mime
    return None


def _is_link_or_junction(path: Path | str) -> bool:
    """Return True if path itself is a symlink or Windows NTFS directory junction."""
    p = io_path(Path(path))
    try:
        if p.is_symlink():
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(p):
                return True
        except OSError:
            return True
    return False


def _make_etag(info: os.stat_result) -> str:
    return (
        f'"{int(info.st_dev):x}-{int(info.st_ino):x}'
        f'-{int(info.st_size):x}-{int(info.st_mtime_ns):x}"'
    )


def _format_last_modified(mtime_ns: int) -> str:
    return formatdate(int(mtime_ns // 1_000_000_000), usegmt=True)


def _if_range_matches(
    if_range: str | None,
    *,
    etag: str,
    mtime_ns: int,
    last_modified: str,
) -> bool:
    """Evaluate RFC 7233 §3.2 If-Range validator against strong ETag or Last-Modified."""
    if not if_range or not isinstance(if_range, str):
        return True
    val = if_range.strip()
    if not val:
        return True
    if val.startswith('"') or val.startswith(("W/", "w/")):
        # RFC 7233 §3.2 requires strong comparison for entity-tags (weak tags never match).
        return not val.startswith(("W/", "w/")) and val == etag
    if val == last_modified:
        return True
    try:
        parsed = parsedate_to_datetime(val)
    except (TypeError, ValueError, IndexError, OverflowError):
        return False
    if parsed is None:
        return False
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp()) == int(mtime_ns // 1_000_000_000)


def _is_darwin_system_symlink(path: Path) -> bool:
    """Allow macOS immutable SIP root compat symlinks (/var, /tmp, /etc -> /private/*) as ancestors."""
    if sys.platform != "darwin":
        return False
    raw = path.as_posix().casefold()
    if raw not in _DARWIN_SYSTEM_SYMLINKS:
        return False
    try:
        return os.path.realpath(path).casefold() == f"/private{raw}"
    except OSError:
        return False


def _norm_stop_key(path: Path) -> str:
    if sys.platform == "darwin":
        return path.as_posix().rstrip("/").casefold() or "/"
    return os.path.normcase(str(path))


def has_link_or_junction(path: Path | str, *, stop_at: Path | None = None) -> bool:
    """Return True if path or any ancestor (up to stop_at if provided) is a link or junction."""
    target = Path(path)
    cur = target
    stop_norm = _norm_stop_key(stop_at) if stop_at is not None else None
    while True:
        if _is_link_or_junction(cur) and not (cur != target and _is_darwin_system_symlink(cur)):
            return True
        if stop_norm is not None and _norm_stop_key(cur) == stop_norm:
            return False
        parent = cur.parent
        if parent == cur:
            return False
        cur = parent


def check_no_link_or_junction(path: Path | str, *, stop_at: Path | None = None) -> None:
    """Raise 403 Problem if path or an ancestor traverses a symlink or NTFS junction."""
    if has_link_or_junction(path, stop_at=stop_at):
        raise W.Problem("resource_denied", "符号链接或目录联接不支持流式视频播放", 403)


def _validate_regular_video_file(
    path: Path | str,
    *,
    explicit_mime: str | None = None,
    stop_at: Path | None = None,
) -> tuple[Path, str, os.stat_result]:
    """Verify path is a regular non-link video file and return (canonical_path, mime, stat)."""
    raw = Path(path)
    check_no_link_or_junction(raw, stop_at=stop_at)
    try:
        canonical = resolve_path(raw, strict=True)
    except OSError as exc:
        raise W.Problem("file_link_unavailable", "视频文件不存在或不可访问", 404) from exc
    check_no_link_or_junction(canonical, stop_at=stop_at)
    try:
        info = os.lstat(io_path(canonical))
    except FileNotFoundError as exc:
        raise W.Problem("file_link_unavailable", "视频文件不存在或不可访问", 404) from exc
    except OSError as exc:
        raise W.Problem("file_link_unavailable", "无法读取视频文件状态", 403) from exc
    if stat.S_ISLNK(info.st_mode):
        raise W.Problem("resource_denied", "符号链接或目录联接不支持流式视频播放", 403)
    if not stat.S_ISREG(info.st_mode):
        raise W.Problem("unsupported_media_type", "目标不是普通视频文件，无法流式播放", 400)
    mime = video_mime_for_path(canonical, explicit_mime=explicit_mime)
    if not mime:
        raise W.Problem(
            "unsupported_media_type",
            "仅支持常见视频格式（MP4、M4V、WebM、MOV、OGV、MKV）的流式播放",
            415,
        )
    return canonical, mime, info


def parse_byte_range(range_header: str | None, total_size: int) -> ByteRangeResult:
    """Parse an HTTP RFC 7233 byte Range header against total_size.

    Supports:
      - bytes=start-end (clamping end to total_size - 1)
      - bytes=start-    (open-ended suffix from start to EOF)
      - bytes=-suffix   (last N bytes, crucial for MP4 moov-at-end fast metadata)
      - multi-range     (safely serves the first satisfiable range if all specs are valid)
      - 0-byte files    (200 with length 0 without Range; 416 with Range)
      - unsatisfiable   (416 Range Not Satisfiable + Content-Range: bytes */<total_size>)
    """
    if isinstance(total_size, bool) or not isinstance(total_size, int) or total_size < 0:
        raise ValueError("total_size must be a non-negative integer")

    full = ByteRangeResult(
        status=200,
        start=0,
        end=total_size - 1 if total_size > 0 else -1,
        length=total_size,
        total_size=total_size,
        content_range=None,
    )
    if not range_header or not isinstance(range_header, str):
        return full

    raw = range_header.strip()
    if not raw or "=" not in raw:
        return full
    unit, _, spec_list = raw.partition("=")
    if unit.strip().lower() != "bytes":
        return full

    raw_specs = [part.strip() for part in spec_list.split(",") if part.strip()]
    if not raw_specs:
        return full

    # Validate syntax of every range spec first (per RFC 7233 §4.4, syntactically
    # invalid Range headers are ignored and served as 200 OK).
    parsed_specs: list[tuple[int | None, int | None]] = []
    for spec in raw_specs:
        if "-" not in spec:
            return full
        start_s, _, end_s = spec.partition("-")
        start_s = start_s.strip()
        end_s = end_s.strip()
        if not start_s and not end_s:
            return full
        if not start_s:
            if not (end_s.isascii() and end_s.isdigit()):
                return full
            parsed_specs.append((None, int(end_s)))
        elif not end_s:
            if not (start_s.isascii() and start_s.isdigit()):
                return full
            parsed_specs.append((int(start_s), None))
        else:
            if not (start_s.isascii() and start_s.isdigit() and end_s.isascii() and end_s.isdigit()):
                return full
            start_v = int(start_s)
            end_v = int(end_s)
            if start_v > end_v:
                return full
            parsed_specs.append((start_v, end_v))

    unsatisfiable = ByteRangeResult(
        status=416,
        start=0,
        end=-1,
        length=0,
        total_size=total_size,
        content_range=f"bytes */{total_size}",
    )
    if total_size == 0:
        return unsatisfiable

    # Pick the first satisfiable byte range (handles single-range and safely
    # handles multi-range without inflating bandwidth or needing multipart framing).
    for start_v, end_v in parsed_specs:
        if start_v is None:
            # Suffix range: bytes=-N
            suffix = end_v or 0
            if suffix <= 0:
                continue
            start = max(0, total_size - suffix)
            end = total_size - 1
        elif end_v is None:
            # Open-ended range: bytes=start-
            if start_v >= total_size:
                continue
            start = start_v
            end = total_size - 1
        else:
            # Closed range: bytes=start-end
            if start_v >= total_size:
                continue
            start = start_v
            end = min(end_v, total_size - 1)
        length = end - start + 1
        return ByteRangeResult(
            status=206,
            start=start,
            end=end,
            length=length,
            total_size=total_size,
            content_range=f"bytes {start}-{end}/{total_size}",
        )

    return unsatisfiable


class TicketStore:
    """Thread-safe in-memory LRU ticket table with sliding TTL and bounded maximum lifetime."""

    def __init__(
        self,
        *,
        max_tickets: int = MAX_TICKETS,
        ttl_sec: int = TICKET_TTL_SEC,
        max_lifetime_sec: int | None = None,
    ):
        self._lock = threading.RLock()
        self._tickets: OrderedDict[str, StreamTicket] = OrderedDict()
        self._max_tickets = max(1, int(max_tickets))
        self._ttl_sec = max(1, int(ttl_sec))
        default_max = max(self._ttl_sec, MAX_TICKET_LIFETIME_SEC)
        self._max_lifetime_sec = (
            max(1, int(max_lifetime_sec)) if max_lifetime_sec is not None else default_max
        )

    @property
    def ttl_sec(self) -> int:
        return self._ttl_sec

    @property
    def max_lifetime_sec(self) -> int:
        return self._max_lifetime_sec

    def _hard_cap(self, item: StreamTicket) -> float:
        return item.max_expires_at if item.max_expires_at > 0 else (item.created_at + self._max_lifetime_sec)

    def _is_expired(self, item: StreamTicket, now: float) -> bool:
        return item.expires_at <= now or self._hard_cap(item) <= now

    def _purge_expired_locked(self, now: float) -> None:
        expired = [tok for tok, item in self._tickets.items() if self._is_expired(item, now)]
        for tok in expired:
            self._tickets.pop(tok, None)

    def issue(
        self,
        path: Path | str,
        *,
        conversation_id: str,
        kind: str,
        file_name: str | None = None,
        mime: str | None = None,
        artifact_id: str | None = None,
        resource_id: str = "",
        project_id: str = "",
        stop_at: Path | None = None,
    ) -> dict[str, Any]:
        if kind not in _VALID_KINDS:
            raise W.Problem("invalid_ticket_kind", "无效的媒体流票据类型", 400)
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise W.Problem("invalid_conversation", "签发视频流票据需要有效会话身份", 400)

        canonical, resolved_mime, info = _validate_regular_video_file(
            path, explicit_mime=mime, stop_at=stop_at
        )
        display_name = (file_name or canonical.name).strip() or canonical.name
        now = time.time()
        max_expires_at = now + self._max_lifetime_sec
        expires_at = min(now + self._ttl_sec, max_expires_at)

        with self._lock:
            self._purge_expired_locked(now)
            while len(self._tickets) >= self._max_tickets:
                self._tickets.popitem(last=False)
            token = secrets.token_urlsafe(32)
            while token in self._tickets:
                token = secrets.token_urlsafe(32)
            record = StreamTicket(
                ticket=token,
                path=canonical,
                mime=resolved_mime,
                conversation_id=conversation_id,
                kind=kind,
                file_name=display_name,
                size_bytes=int(info.st_size),
                mtime_ns=int(info.st_mtime_ns),
                created_at=now,
                expires_at=expires_at,
                artifact_id=artifact_id,
                st_dev=int(info.st_dev),
                st_ino=int(info.st_ino),
                etag=_make_etag(info),
                max_expires_at=max_expires_at,
                resource_id=str(resource_id or ""),
                project_id=str(project_id or ""),
            )
            self._tickets[token] = record

        return {
            "ok": True,
            "ticket": token,
            "streamPath": f"{STREAM_PREFIX}{token}",
            "mime": resolved_mime,
            "sizeBytes": int(info.st_size),
            "fileName": display_name,
            "expiresInSec": min(self._ttl_sec, self._max_lifetime_sec),
        }

    def get(self, token: str, *, touch: bool = True) -> StreamTicket | None:
        if not isinstance(token, str) or not TOKEN_RE.fullmatch(token):
            return None
        now = time.time()
        with self._lock:
            item = self._tickets.get(token)
            if item is None:
                return None
            hard_cap = self._hard_cap(item)
            if item.expires_at <= now or hard_cap <= now:
                self._tickets.pop(token, None)
                return None
            if touch:
                item.expires_at = min(now + self._ttl_sec, hard_cap)
                self._tickets.move_to_end(token)
            return item

    def revoke_ticket(self, token: str) -> bool:
        with self._lock:
            return self._tickets.pop(token, None) is not None

    def revoke_conversation(self, conversation_id: str) -> int:
        if not isinstance(conversation_id, str) or not conversation_id:
            return 0
        with self._lock:
            targets = [
                tok
                for tok, item in self._tickets.items()
                if item.conversation_id == conversation_id
            ]
            for tok in targets:
                self._tickets.pop(tok, None)
            return len(targets)

    def revoke_artifact(self, conversation_id: str, artifact_id: str) -> int:
        if not conversation_id or not artifact_id:
            return 0
        with self._lock:
            targets = [
                tok
                for tok, item in self._tickets.items()
                if item.conversation_id == conversation_id and item.artifact_id == artifact_id
            ]
            for tok in targets:
                self._tickets.pop(tok, None)
            return len(targets)

    def revoke_resource(self, project_id: str, resource_id: str) -> int:
        if not isinstance(project_id, str) or not project_id or not isinstance(resource_id, str) or not resource_id:
            return 0
        with self._lock:
            targets = [
                tok
                for tok, item in self._tickets.items()
                if item.project_id == project_id and item.resource_id == resource_id
            ]
            for tok in targets:
                self._tickets.pop(tok, None)
            return len(targets)

    def revoke_project(self, project_id: str) -> int:
        if not isinstance(project_id, str) or not project_id:
            return 0
        with self._lock:
            targets = [
                tok
                for tok, item in self._tickets.items()
                if item.project_id == project_id
            ]
            for tok in targets:
                self._tickets.pop(tok, None)
            return len(targets)

    def clear(self) -> None:
        with self._lock:
            self._tickets.clear()

    def count(self) -> int:
        with self._lock:
            self._purge_expired_locked(time.time())
            return len(self._tickets)


_STORE = TicketStore()


def issue_ticket(
    path: Path | str,
    *,
    conversation_id: str,
    kind: str,
    file_name: str | None = None,
    mime: str | None = None,
    artifact_id: str | None = None,
    resource_id: str = "",
    project_id: str = "",
    stop_at: Path | None = None,
) -> dict[str, Any]:
    return _STORE.issue(
        path,
        conversation_id=conversation_id,
        kind=kind,
        file_name=file_name,
        mime=mime,
        artifact_id=artifact_id,
        resource_id=resource_id,
        project_id=project_id,
        stop_at=stop_at,
    )


def get_ticket(token: str, *, touch: bool = True) -> StreamTicket | None:
    return _STORE.get(token, touch=touch)


def revoke_ticket(token: str) -> bool:
    return _STORE.revoke_ticket(token)


def revoke_conversation(conversation_id: str) -> int:
    return _STORE.revoke_conversation(conversation_id)


def revoke_artifact(conversation_id: str, artifact_id: str) -> int:
    return _STORE.revoke_artifact(conversation_id, artifact_id)


def revoke_resource(project_id: str, resource_id: str) -> int:
    return _STORE.revoke_resource(project_id, resource_id)


def revoke_project(project_id: str) -> int:
    return _STORE.revoke_project(project_id)


def clear_all() -> None:
    _STORE.clear()


def _send_error(handler: Any, status: int, message: str, *, head_only: bool) -> None:
    payload = json.dumps({"ok": False, "error": message}, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Cache-Control", "no-store, private")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Cross-Origin-Resource-Policy", "cross-origin")
    if hasattr(handler, "_cors"):
        handler._cors()
    handler.end_headers()
    if head_only:
        return
    try:
        handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        handler.close_connection = True
    except OSError as exc:
        if _is_client_disconnect(exc):
            handler.close_connection = True
        else:
            handler.close_connection = True


def _is_client_disconnect(exc: BaseException) -> bool:
    if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
        return True
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in _SOCKET_ABORT_WINERRORS:
            return True
        if getattr(exc, "errno", None) in _SOCKET_ABORT_ERRNOS:
            return True
    return False


def serve_stream(
    handler: Any,
    token: str,
    *,
    head_only: bool = False,
    store: TicketStore | None = None,
) -> None:
    """Serve GET or HEAD /api/v2/media/stream/<ticket> with RFC 7233 Range chunking."""
    active_store = store or _STORE
    ticket = active_store.get(token, touch=True)
    if ticket is None:
        _send_error(handler, 404, "视频流票据无效或已过期", head_only=head_only)
        return

    # Re-verify regular file and reject any symlink or Windows NTFS junction on every read.
    if has_link_or_junction(ticket.path):
        active_store.revoke_ticket(token)
        _send_error(handler, 403, "符号链接或目录联接不支持流式视频播放", head_only=head_only)
        return

    native = io_path(ticket.path)
    try:
        lst = os.lstat(native)
    except FileNotFoundError:
        active_store.revoke_ticket(token)
        _send_error(handler, 404, "视频文件不存在或已移动", head_only=head_only)
        return
    except OSError:
        active_store.revoke_ticket(token)
        _send_error(handler, 404, "视频文件当前不可访问", head_only=head_only)
        return

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        active_store.revoke_ticket(token)
        _send_error(handler, 403, "目标不是常规文件，拒绝流式读取", head_only=head_only)
        return

    try:
        fh = native.open("rb")
    except FileNotFoundError:
        active_store.revoke_ticket(token)
        _send_error(handler, 404, "视频文件不存在或已移动", head_only=head_only)
        return
    except OSError:
        _send_error(handler, 404, "无法打开视频文件", head_only=head_only)
        return

    with fh:
        fst = os.fstat(fh.fileno())
        if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
            active_store.revoke_ticket(token)
            _send_error(handler, 403, "视频文件身份发生变化，拒绝流式读取", head_only=head_only)
            return

        if (
            fst.st_dev != ticket.st_dev
            or fst.st_ino != ticket.st_ino
            or fst.st_size != ticket.size_bytes
            or fst.st_mtime_ns != ticket.mtime_ns
        ):
            active_store.revoke_ticket(token)
            msg = (
                "视频成果内容已变化，请重新加载"
                if ticket.kind == "artifact"
                else "视频文件内容已变化，请重新加载"
            )
            _send_error(handler, 409, msg, head_only=head_only)
            return

        total_size = int(fst.st_size)
        current_etag = ticket.etag or _make_etag(fst)
        last_modified = _format_last_modified(int(fst.st_mtime_ns))
        req_headers = getattr(handler, "headers", None)
        range_header = req_headers.get("Range") if req_headers else None
        if_range_header = req_headers.get("If-Range") if req_headers else None
        if range_header and if_range_header and not _if_range_matches(
            if_range_header,
            etag=current_etag,
            mtime_ns=int(fst.st_mtime_ns),
            last_modified=last_modified,
        ):
            range_header = None
        byte_range = parse_byte_range(range_header, total_size)

        if byte_range.status == 416:
            handler.send_response(416)
            handler.send_header("Content-Type", ticket.mime)
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Content-Range", byte_range.content_range or f"bytes */{total_size}")
            handler.send_header("Content-Length", "0")
            handler.send_header("ETag", current_etag)
            handler.send_header("Last-Modified", last_modified)
            handler.send_header("Cache-Control", "no-store, private")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Cross-Origin-Resource-Policy", "cross-origin")
            handler.send_header(
                "Access-Control-Expose-Headers",
                "Content-Range, Accept-Ranges, Content-Length, ETag, Last-Modified",
            )
            if hasattr(handler, "_cors"):
                handler._cors()
            handler.end_headers()
            return

        handler.send_response(byte_range.status)
        handler.send_header("Content-Type", ticket.mime)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(byte_range.length))
        if byte_range.content_range:
            handler.send_header("Content-Range", byte_range.content_range)
        handler.send_header("ETag", current_etag)
        handler.send_header("Last-Modified", last_modified)
        handler.send_header("Cache-Control", "no-store, private")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cross-Origin-Resource-Policy", "cross-origin")
        handler.send_header(
            "Access-Control-Expose-Headers",
            "Content-Range, Accept-Ranges, Content-Length, ETag, Last-Modified",
        )
        if hasattr(handler, "_cors"):
            handler._cors()
        handler.end_headers()

        if head_only or byte_range.length == 0:
            return

        fh.seek(byte_range.start)
        remaining = byte_range.length
        while remaining > 0:
            chunk = fh.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                handler.close_connection = True
                return
            try:
                handler.wfile.write(chunk)
            except BaseException as exc:
                if _is_client_disconnect(exc):
                    handler.close_connection = True
                    return
                raise
            remaining -= len(chunk)
