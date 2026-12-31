"""Four-tier scoped token auth, route policy, per-tenant isolation, and Batch 21 routes.

Scopes: read | run (implies read) | approve (implies read) | admin (implies all; fail-closed default).
Startup root token (`api-token` / `HARNESS_TOKEN` / `HARNESS_AUTH_TOKEN`) always authenticates as root admin.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib, hmac, json, math, os, re, secrets, subprocess, sys, tempfile, time
from pathlib import Path
from typing import Any
import urllib.parse, urllib.request

from . import paths as P
from .filelock import FileLock, read_text

SCOPES: tuple[str, ...] = ("read", "run", "approve", "admin")
SCOPE_SET: frozenset[str] = frozenset(SCOPES)
IMPLIED_SCOPES: dict[str, frozenset[str]] = {
    "read": frozenset({"read"}),
    "run": frozenset({"read", "run"}),
    "approve": frozenset({"read", "approve"}),
    "admin": frozenset({"read", "run", "approve", "admin"}),
}
TOKEN_PREFIX, TOKEN_STORE_SCHEMA_VERSION = "modot_st_", 1
MAX_LABEL_LEN, MAX_TTL_SEC, MAX_SESSION_IDS = 120, 365 * 86400 * 10, 128

_SESSION_ID_RX = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_TOKEN_ID_RX = re.compile(r"^tok_[a-f0-9]{16}$")
_TENANT_ID_RX = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_INTERNAL_MCP_ROUTES = frozenset({
    "/api/v2/cli-engines/mcp-call", "/api/v2/cli-engines/warm-turn",
    "/api/v2/cli-engines/warm-attach", "/api/v2/cli-engines/warm-status", "/api/v2/cli-engines/warm-stop",
})

_AUTH_TOKEN_ITEM_RX = re.compile(r"^/api/v2/auth/tokens/([^/]+)$")
_THREAD_PLAN_RX = re.compile(r"^/api/v2/conversations/threads/([^/]+)/plan$")
_THREAD_EXPORT_RX = re.compile(r"^/api/v2/conversations/threads/([^/]+)/export$")
_APPROVAL_ALIAS_RX = re.compile(r"^/api/v2/approvals/([^/]+)/(decide|allow|deny)$")
_APPROVAL_DECIDE_RX = re.compile(
    r"^/api/v2/(?:permissions/(?:decide|requests/([^/]+)/decide|([^/]+))|approvals/(?:decide|([^/]+)/(?:decide|allow|deny)))$"
)
_APPROVAL_READ_RX = re.compile(r"^/api/v2/(?:permissions/(?:requests/([^/]+)|([^/]+))|approvals/([^/]+))$")
_THREAD_SESSION_RX = re.compile(r"^/api/v2/conversations/threads/([^/]+)(?:/.*)?$")
_WS_THREAD_SESSION_RX = re.compile(r"^/api/v2/workspaces/[^/]+/threads/([^/]+)(?:/.*)?$")
_TRACE_SESSION_RX = re.compile(r"^/api/v2/desktop/trace/([^/]+)(?:/.*)?$")
_LEGACY_SESSION_RX = re.compile(r"^/api/sessions/([^/]+)(?:/.*)?$")

_ADMIN_ANY_METHOD_PATTERNS = (re.compile(r"^/api/v2/auth/tokens(?:/[^/]+)?$"),)
_ADMIN_THREAD_POST_PATTERNS = (re.compile(r"^/api/v2/(?:conversations|workspaces/[^/]+)/threads/[^/]+/(?:permissions|scope|delete)$"),)
_ADMIN_VOICE_POST_PATTERNS = (
    re.compile(r"^/api/v2/voice/(?:settings|local-model/(?:download|cancel|delete))$"),
)
_ADMIN_VOICE_DELETE_PATTERNS = (
    re.compile(r"^/api/v2/voice/local-model$"),
)
_APPROVE_POST_PATTERNS = (
    _APPROVAL_DECIDE_RX,
    re.compile(r"^/api/v2/conversations/threads/[^/]+/restorations/[^/]+/(?:approve|revoke)$"),
    re.compile(r"^/api/v2/(?:conversations|workspaces/[^/]+)/threads/[^/]+/resolve$"),
    re.compile(r"^/api/grants$"),
    re.compile(r"^/api/sessions/[^/]+/pending/resolve$"),
)
_RUN_POST_PATTERNS = (
    re.compile(r"^/api/v2/conversations/threads$"),
    re.compile(
        r"^/api/v2/conversations/threads/[^/]+/(?:send|resume|stop|rewind(?:/undo)?|takeover|engine|archive|fork"
        r"|organization|attachments|artifacts(?:/.*)?|questions|discussions|delegations(?:/.*)?|subtasks(?:/.*)?"
        r"|context(?:/compact)?|execution|corrections(?:/.*)?|delivery(?:/.*)?|integrations(?:/.*)?|project-work(?:/.*)?"
        r"|project-activity|project-processes/[^/]+/stop|previews(?:/.*)?|agent-debuggers(?:/.*)?|atlas-preview(?:/.*)?"
        r"|test-workroom|local-environment|worktree-session|record(?:/.*)?)$"
    ),
    re.compile(r"^/api/v2/workspaces/[^/]+/threads(?:/[^/]+/(?:send|stop|archive|fork))?$"),
    re.compile(r"^/api/v2/workspaces/[^/]+/(?:checks|terminals|file|git|reviews|pull-request|worktrees)$"),
    re.compile(r"^/api/v2/processes/[^/]+/(?:stop|input|resize)$"),
    re.compile(r"^/api/v2/debug/[^/]+(?:/.*)?$"),
    re.compile(r"^/api/v2/events/trigger$"),
    re.compile(r"^/api/v2/scheduled-tasks/[^/]+/(?:trigger|dismiss-waiting)$"),
    re.compile(r"^/api/v2/voice/transcribe$"),
    re.compile(r"^/api/v2/desktop/(?:resume|stop|clear-focus|efficiency|trace(?:/[^/]+)?/export-bench|isolated/sessions(?:/[^/]+/(?:stop|control))?)$"),
    re.compile(r"^/api/v2/commands/expand$"),
    re.compile(r"^/api/v2/workroom/(?:open|locations/resolve|linked-file(?:/.*)?)$"),
    re.compile(r"^/api/operations/reconcile$"),
    re.compile(r"^/api/sessions/[^/]+/(?:stop|sub/\d{1,4}/(?:stop|steer|apply))$"),
)
_RUN_PUT_DELETE_PATTERNS = (re.compile(r"^/api/v2/conversations/threads/[^/]+/host-context$"),)
_RUN_DELETE_PATTERNS = (re.compile(r"^/api/v2/desktop/isolated/sessions/[^/]+$"),)


class ScopedAuthError(ValueError):
    """Structured validation/authorization error carrying an HTTP status and stable error code."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, int(status)

    def to_payload(self) -> dict[str, Any]:
        return {"ok": False, "code": self.code, "errorCode": self.code, "error": self.message}


def _err(code: str, message: str, status: int) -> tuple[int, dict[str, Any]]:
    return status, {"ok": False, "code": code, "errorCode": code, "error": message}


@dataclass(frozen=True)
class AuthPrincipal:
    """Authenticated caller identity resolved from the root token or a scoped token."""

    token_id: str | None
    label: str
    is_root: bool
    scopes: tuple[str, ...]
    effective_scopes: frozenset[str]
    session_ids: tuple[str, ...] | None = None
    expires_at: float | None = None

    def has_scope(self, required: str) -> bool:
        return required in self.effective_scopes

    def allows_session(self, session_id: str | None) -> bool:
        return self.session_ids is None or not session_id or session_id in self.session_ids

    def canonical_effective_scopes(self) -> list[str]:
        return [s for s in SCOPES if s in self.effective_scopes]

    def to_whoami(self) -> dict[str, Any]:
        return {
            "ok": True, "isRoot": self.is_root, "tokenId": self.token_id, "label": self.label,
            "scopes": self.canonical_effective_scopes(), "grantedScopes": list(self.scopes),
            "sessionIds": list(self.session_ids) if self.session_ids is not None else None,
            "expiresAt": self.expires_at,
        }


def root_principal() -> AuthPrincipal:
    return AuthPrincipal(None, "root", True, ("admin",), IMPLIED_SCOPES["admin"], None, None)


def expand_scopes(scopes: list[str] | tuple[str, ...] | set[str]) -> frozenset[str]:
    return frozenset().union(*(IMPLIED_SCOPES.get(s, ()) for s in scopes))


def normalize_scopes(raw_scopes: Any) -> tuple[str, ...]:
    items = [raw_scopes] if isinstance(raw_scopes, str) else (list(raw_scopes) if isinstance(raw_scopes, (list, tuple, set, frozenset)) else None)
    if not items:
        raise ScopedAuthError("invalid_scope", "scopes must be a non-empty list of scope names", 400)
    found: set[str] = set()
    for item in items:
        if not isinstance(item, str) or (clean := item.strip().lower()) not in SCOPE_SET:
            raise ScopedAuthError("invalid_scope", f"unknown scope {item!r}; allowed: {', '.join(SCOPES)}", 400)
        found.add(clean)
    return tuple(s for s in SCOPES if s in found)


def _normalize_session_ids(raw_ids: Any) -> tuple[str, ...] | None:
    if raw_ids is None:
        return None
    if not isinstance(raw_ids, (list, tuple, set, frozenset)) or not (1 <= len(raw_ids) <= MAX_SESSION_IDS):
        raise ScopedAuthError("invalid_session_ids", f"sessionIds must be null or 1..{MAX_SESSION_IDS} valid IDs", 400)
    out: list[str] = []
    for raw in raw_ids:
        if not isinstance(raw, str) or not (sid := raw.strip()) or sid in (".", "..") or not _SESSION_ID_RX.fullmatch(sid):
            raise ScopedAuthError("invalid_session_ids", f"invalid sessionId: {raw!r}", 400)
        if sid not in out:
            out.append(sid)
    return tuple(out)


def _normalize_ttl(raw_ttl: Any) -> float | None:
    if raw_ttl is None or raw_ttl == "":
        return None
    if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, (int, float)) or not math.isfinite(float(raw_ttl)) or not (0 < float(raw_ttl) <= MAX_TTL_SEC):
        raise ScopedAuthError("invalid_ttl", f"ttlSec must be between 0 and {MAX_TTL_SEC}", 400)
    return float(raw_ttl)

def _normalize_label(raw_label: Any) -> str:
    if raw_label is None:
        return ""
    if not isinstance(raw_label, str):
        raise ScopedAuthError("invalid_label", "label must be a string", 400)
    return raw_label.strip()[:MAX_LABEL_LEN]

def _hash_token(raw_token: str) -> str: return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

def token_store_path(data_root: Path | None = None) -> Path:
    return (Path(data_root).expanduser().resolve() if data_root is not None else P.data_root()) / "security" / "scoped_tokens.json"

def _chmod_restrictive(path: Path, is_dir: bool = False) -> None:
    if os.name != "nt":
        try: os.chmod(path, 0o700 if is_dir else 0o600)
        except OSError: pass

def _write_store_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_restrictive(path.parent, is_dir=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".scoped-tokens-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            _chmod_restrictive(Path(tmp_name))
            fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            fh.flush()
            try: os.fsync(fh.fileno())
            except OSError: pass
        deadline = time.monotonic() + 1.0
        while True:
            try: os.replace(tmp_name, str(path)); break
            except PermissionError as err:
                if os.name != "nt" or getattr(err, "winerror", None) not in (5, 32, 33) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        _chmod_restrictive(path)
    finally:
        if os.path.exists(tmp_name):
            try: os.unlink(tmp_name)
            except OSError: pass


def _read_store(path: Path) -> dict[str, Any]:
    empty: dict[str, Any] = {"schemaVersion": TOKEN_STORE_SCHEMA_VERSION, "tokens": []}
    if not path.is_file():
        return empty
    try:
        parsed = json.loads(read_text(path))
    except (OSError, ValueError):
        return empty
    return {"schemaVersion": TOKEN_STORE_SCHEMA_VERSION, "tokens": list(parsed["tokens"])} if isinstance(parsed, dict) and isinstance(parsed.get("tokens"), list) else empty


def _public_record(rec: dict[str, Any], *, now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    scopes = tuple(s for s in SCOPES if s in set(rec.get("scopes") or ()))
    revoked_at, expires_at = rec.get("revokedAt"), rec.get("expiresAt")
    return {
        "id": str(rec.get("id") or ""), "label": str(rec.get("label") or ""),
        "scopes": list(scopes), "effectiveScopes": [s for s in SCOPES if s in expand_scopes(scopes)],
        "sessionIds": list(rec["sessionIds"]) if isinstance(rec.get("sessionIds"), list) else None,
        "createdAt": rec.get("createdAt"), "expiresAt": expires_at, "revokedAt": revoked_at,
        "active": revoked_at is None and not (expires_at is not None and ts >= float(expires_at)),
    }


def mint_token(
    *, scopes: list[str] | tuple[str, ...] | set[str], label: str = "",
    ttl_sec: float | int | None = None, session_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    data_root: Path | None = None,
) -> dict[str, Any]:
    """Mint a scoped bearer token, persisting ONLY its SHA-256 hash and metadata."""
    clean_scopes, clean_label = normalize_scopes(scopes), _normalize_label(label)
    clean_ttl, clean_sessions = _normalize_ttl(ttl_sec), _normalize_session_ids(session_ids)
    now, raw_token = time.time(), TOKEN_PREFIX + secrets.token_urlsafe(32)
    record: dict[str, Any] = {
        "id": "tok_" + secrets.token_hex(8), "label": clean_label,
        "tokenHash": _hash_token(raw_token), "scopes": list(clean_scopes),
        "sessionIds": list(clean_sessions) if clean_sessions is not None else None,
        "createdAt": now, "expiresAt": (now + clean_ttl) if clean_ttl is not None else None, "revokedAt": None,
    }
    store_path = token_store_path(data_root)
    lock_path = store_path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    _chmod_restrictive(lock_path.parent, is_dir=True)
    with FileLock(lock_path):
        store = _read_store(store_path)
        store["tokens"].append(record)
        _write_store_atomic(store_path, store)
    meta = _public_record(record, now=now)
    return {"ok": True, "token": raw_token, "tokenInfo": meta, **meta}


def list_tokens(*, data_root: Path | None = None, include_revoked: bool = True) -> list[dict[str, Any]]:
    """List token metadata only (never exposes plaintext tokens or token hashes)."""
    now = time.time()
    return [
        _public_record(rec, now=now)
        for rec in _read_store(token_store_path(data_root))["tokens"]
        if isinstance(rec, dict) and (include_revoked or rec.get("revokedAt") is None)
    ]


def revoke_token(token_id: str, *, data_root: Path | None = None) -> dict[str, Any] | None:
    """Revoke a scoped token immediately by ID. Returns updated metadata or None if missing."""
    tid, store_path = str(token_id or "").strip(), token_store_path(data_root)
    if not tid or not _TOKEN_ID_RX.fullmatch(tid) or not store_path.is_file():
        return None
    with FileLock(store_path.with_suffix(".lock")):
        store, now = _read_store(store_path), time.time()
        for rec in store["tokens"]:
            if isinstance(rec, dict) and rec.get("id") == tid:
                if rec.get("revokedAt") is None:
                    rec["revokedAt"] = now
                _write_store_atomic(store_path, store)
                return _public_record(rec, now=now)
    return None


def authenticate_token(
    raw_token: str, root_token: str, *, data_root: Path | None = None, now: float | None = None,
) -> AuthPrincipal | None:
    """Authenticate root or scoped token using constant-time comparisons."""
    if not isinstance(raw_token, str) or not raw_token:
        return None
    if isinstance(root_token, str) and root_token and hmac.compare_digest(raw_token, root_token):
        return root_principal()
    if not raw_token.startswith(TOKEN_PREFIX):
        return None
    candidate_hash, matched = _hash_token(raw_token), None
    for rec in _read_store(token_store_path(data_root))["tokens"]:
        if isinstance(rec, dict) and isinstance(h := rec.get("tokenHash"), str) and len(h) == 64 and hmac.compare_digest(h, candidate_hash):
            matched = rec
    if matched is None or matched.get("revokedAt") is not None:
        return None
    ts, expires_at = (time.time() if now is None else float(now)), matched.get("expiresAt")
    if expires_at is not None and ts >= float(expires_at):
        return None
    try:
        scopes = normalize_scopes(matched.get("scopes"))
        raw_sessions = matched.get("sessionIds")
        session_ids = _normalize_session_ids(raw_sessions) if raw_sessions is not None else None
    except ScopedAuthError:
        return None
    return AuthPrincipal(
        token_id=str(matched.get("id") or "") or None, label=str(matched.get("label") or ""),
        is_root=False, scopes=scopes, effective_scopes=expand_scopes(scopes),
        session_ids=session_ids, expires_at=float(expires_at) if expires_at is not None else None,
    )


def required_scope_for_request(method: str, path: str) -> str:
    """Resolve canonical required scope (`read`/`run`/`approve`/`admin`). Unknown mutations fail closed to `admin`."""
    m = str(method or "").strip().upper()
    clean_path = urllib.parse.urlparse(str(path or "")).path.rstrip("/") or "/"
    if any(rx.fullmatch(clean_path) for rx in _ADMIN_ANY_METHOD_PATTERNS):
        return "admin"
    if (clean_path == "/api/v2/auth/whoami" and m in ("GET", "HEAD")) or (_THREAD_EXPORT_RX.fullmatch(clean_path) and m in ("GET", "HEAD", "POST")):
        return "read"
    if m in ("GET", "HEAD", "OPTIONS"):
        return "read"
    if m == "POST":
        if any(rx.fullmatch(clean_path) for rx in _ADMIN_THREAD_POST_PATTERNS) or any(
            rx.fullmatch(clean_path) for rx in _ADMIN_VOICE_POST_PATTERNS
        ):
            return "admin"
        if any(rx.fullmatch(clean_path) for rx in _APPROVE_POST_PATTERNS):
            return "approve"
        if any(rx.fullmatch(clean_path) for rx in _RUN_POST_PATTERNS):
            return "run"
        return "admin"
    if m == "DELETE" and any(rx.fullmatch(clean_path) for rx in _ADMIN_VOICE_DELETE_PATTERNS):
        return "admin"
    if m == "DELETE" and any(rx.fullmatch(clean_path) for rx in _RUN_DELETE_PATTERNS):
        return "run"
    if m in ("PUT", "DELETE") and any(rx.fullmatch(clean_path) for rx in _RUN_PUT_DELETE_PATTERNS):
        return "run"
    return "admin"


_SESSION_FIELD_KEYS = ("sessionId", "session_id", "conversationId", "conversation_id", "threadId", "thread_id", "session")
_REQUEST_ID_KEYS = ("requestId", "request_id")


def _lookup_approval_session(request_id: str) -> str | None:
    try:
        from . import permissions as _perm
        with _perm.database() as db:
            found = db.execute("SELECT data FROM requests WHERE id=?", (request_id,)).fetchone()
        return (str(json.loads(found[0]).get("sessionId") or "").strip() or None) if found else None
    except Exception:
        return None


def _collect_session_refs(path: str, query: dict[str, list[str]] | None = None, body: Any = None) -> tuple[list[str], bool]:
    """Collect ALL referenced session IDs across path, approval lookups, query, and body."""
    clean_path, sids, unresolved_approval = urllib.parse.urlparse(str(path or "")).path.rstrip("/") or "/", [], False
    def _add_sid(raw: Any) -> None:
        if isinstance(raw, str) and (val := raw.strip()) and val not in sids: sids.append(val)
    def _add_req_id(raw: Any) -> None:
        nonlocal unresolved_approval
        if isinstance(raw, str) and (req_id := raw.strip()):
            if sid := _lookup_approval_session(req_id): _add_sid(sid)
            else: unresolved_approval = True
    for rx in (_THREAD_SESSION_RX, _WS_THREAD_SESSION_RX, _LEGACY_SESSION_RX):
        if m := rx.fullmatch(clean_path): _add_sid(urllib.parse.unquote(m.group(1)))
    if (m_trace := _TRACE_SESSION_RX.fullmatch(clean_path)) and m_trace.group(1) not in {"frame", "export-bench"}:
        _add_sid(urllib.parse.unquote(m_trace.group(1)))
    for rx in (_APPROVAL_DECIDE_RX, _APPROVAL_READ_RX):
        if m_app := rx.fullmatch(clean_path):
            if req_id := next((urllib.parse.unquote(g).strip() for g in m_app.groups() if g), ""): _add_req_id(req_id)
            break
    if isinstance(query, dict):
        for key in _SESSION_FIELD_KEYS:
            for val in (query.get(key) or ()): _add_sid(val)
        for key in _REQUEST_ID_KEYS:
            for val in (query.get(key) or ()): _add_req_id(val)
    if isinstance(body, dict):
        for key in _SESSION_FIELD_KEYS:
            val = body.get(key)
            for item in (val if isinstance(val, (list, tuple)) else (val,)): _add_sid(item)
        for key in _REQUEST_ID_KEYS: _add_req_id(body.get(key))
    return sids, unresolved_approval

def extract_target_session_ids(path: str, query: dict[str, list[str]] | None = None, body: Any = None) -> list[str]:
    """Return every session ID referenced by path, approval lookup, query params, or JSON body."""
    return _collect_session_refs(path, query=query, body=body)[0]

def extract_target_session_id(path: str, query: dict[str, list[str]] | None = None, body: Any = None) -> str | None:
    """Return the first referenced session ID, or None if the request is not session-targeted."""
    sids = extract_target_session_ids(path, query=query, body=body)
    return sids[0] if sids else None


def authorize_request(
    principal: AuthPrincipal | None, method: str, path: str, *,
    query: dict[str, list[str]] | None = None, body: Any = None, data_root: Path | None = None,
) -> tuple[int, dict[str, Any]] | None:
    """Return `(status, error_payload)` if caller lacks required scope or session access, else `None`."""
    _ = data_root
    if principal is None:
        return 401, {"ok": False, "code": "unauthorized", "errorCode": "unauthorized", "error": "Authentication required", "auth": True}
    required, granted = required_scope_for_request(method, path), principal.canonical_effective_scopes()
    if not principal.has_scope(required):
        return 403, {
            "ok": False, "code": "insufficient_scope", "errorCode": "insufficient_scope",
            "requiredScope": required, "grantedScopes": granted,
            "error": f"Insufficient token scope: requires '{required}', granted {granted}",
        }
    if principal.session_ids is not None:
        clean_path = urllib.parse.urlparse(str(path or "")).path.rstrip("/") or "/"
        target_sids, unresolved_approval = _collect_session_refs(clean_path, query=query, body=body)
        denied_sid = next((sid for sid in target_sids if not principal.allows_session(sid)), None)
        if denied_sid is not None or unresolved_approval or (clean_path == "/api/v2/events/stream" and not target_sids):
            return 403, {
                "ok": False, "code": "session_scope_denied", "errorCode": "session_scope_denied",
                "requiredScope": required, "grantedScopes": granted,
                "sessionId": denied_sid, "allowedSessionIds": list(principal.session_ids),
                "error": f"Token is not authorized for session '{denied_sid}'" if denied_sid else "Session-scoped token requires an authorized sessionId",
            }
    return None


def authorize_internal_route(handler: Any, req_path: str, sv_module: Any) -> bool | None:
    """Authenticate internal agent-gateway / CLI-MCP routes; return None for normal user routes."""
    if req_path == "/api/agent-tools":
        from . import agent_gateway
        ok = handler.command == "POST" and bool(agent_gateway.authorize(handler.headers.get("X-Harness-Agent-Token"), sv_module))
        if ok:
            handler._principal = root_principal()
        return ok
    if req_path in _INTERNAL_MCP_ROUTES:
        if handler.command != "POST":
            return False
        from . import cli_engines as _ce
        if (auth_ctx := _ce.authorize_mcp_token(handler.headers.get("X-Modot-Mcp-Token") or "")) is None:
            return False
        handler._mcp_auth, handler._principal = auth_ctx, root_principal()
        return True
    return None


def _parse_bool_flag(raw: Any, default: bool = True) -> bool:
    if raw is None or raw == "": return default
    if isinstance(raw, bool): return raw
    s = str(raw).strip().lower()
    return False if s in ("0", "false", "no", "off") else (True if s in ("1", "true", "yes", "on") else default)

def _validate_path_session_id(raw_sid: str) -> str:
    sid = urllib.parse.unquote(str(raw_sid or "")).strip()
    if not sid or sid in (".", "..") or not _SESSION_ID_RX.fullmatch(sid):
        raise ScopedAuthError("invalid_session_id", "Invalid session ID", 400)
    return sid

def _exc_response(exc: Exception, default_code: str, default_status: int = 400) -> tuple[int, dict[str, Any]]:
    if isinstance(exc, FileNotFoundError): return _err("not_found", "Resource not found", 404)
    return _err(str(getattr(exc, "code", default_code) or default_code), str(getattr(exc, "message", exc)), int(getattr(exc, "status", default_status) or default_status))

def _handle_plan_get(raw_sid: str, sv_module: Any) -> tuple[int, dict[str, Any]]:
    try:
        sid = _validate_path_session_id(raw_sid)
        from . import plan_todo
    except ScopedAuthError as exc: return exc.status, exc.to_payload()
    except ImportError: return _err("plan_module_unavailable", "Plan module unavailable", 503)
    try:
        resolver = getattr(sv_module, "_resolve_sid", None)
        sdir = resolver(sid) if callable(resolver) else None
        res = plan_todo.get_plan(sdir if sdir is not None else sid)
        out = dict(res) if isinstance(res, dict) else {"ok": True, "plan": res}
        out.setdefault("ok", True); out.setdefault("sessionId", sid)
        return 200, out
    except Exception as exc: return _exc_response(exc, "plan_error")

def _handle_export(raw_sid: str, query: dict[str, list[str]], body: dict[str, Any] | None) -> tuple[int, dict[str, Any]]:
    try: sid = _validate_path_session_id(raw_sid)
    except ScopedAuthError as exc: return exc.status, exc.to_payload()
    b = body if isinstance(body, dict) else {}
    raw_fmt = str(b.get("format") or b.get("fmt") or (query.get("format") or query.get("fmt") or [""])[0] or "markdown").strip().lower()
    raw_fmt = "markdown" if raw_fmt == "md" else raw_fmt
    if raw_fmt not in ("markdown", "html"):
        return _err("invalid_format", "format must be 'markdown' or 'html'", 400)
    include_tools = _parse_bool_flag(b.get("includeTools", b.get("include_tools", (query.get("includeTools") or query.get("include_tools") or [None])[0])), True)
    include_plan = _parse_bool_flag(b.get("includePlan", b.get("include_plan", (query.get("includePlan") or query.get("include_plan") or [None])[0])), True)
    title = b.get("title") if isinstance(b.get("title"), str) else ((query.get("title") or [None])[0])
    try: from . import conversation_export
    except ImportError: return _err("export_module_unavailable", "Conversation export module unavailable", 503)
    try:
        res = conversation_export.export_conversation(sid, fmt=raw_fmt, include_tools=include_tools, include_plan=include_plan, title=title)
        out = dict(res) if isinstance(res, dict) else {"ok": True, "content": str(res)}
        out.setdefault("ok", True)
        return 200, out
    except Exception as exc: return _exc_response(exc, "export_error")

def _handle_cache_metrics(query: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
    raw_sid = (query.get("sessionId") or query.get("session_id") or [""])[0].strip()
    try: session_id = _validate_path_session_id(raw_sid) if raw_sid else None
    except ScopedAuthError as exc: return exc.status, exc.to_payload()
    raw_limit = (query.get("limitTurns") or query.get("limit_turns") or query.get("limit") or [""])[0].strip()
    try: limit_turns = max(1, min(500, int(raw_limit))) if raw_limit else 20
    except ValueError: return _err("invalid_limit", "limitTurns must be an integer", 400)
    try: from . import cache_metrics
    except ImportError: return _err("cache_metrics_unavailable", "Cache metrics module unavailable", 503)
    try:
        res = cache_metrics.get_cache_metrics_summary(session_id=session_id, limit_turns=limit_turns)
        out = dict(res) if isinstance(res, dict) else {"ok": True}
        out.setdefault("ok", True)
        return 200, out
    except Exception as exc: return _exc_response(exc, "cache_metrics_error", 500)


def dispatch_get(handler: Any, path: str, query: dict[str, list[str]], data_root: Path, sv_module: Any) -> bool:
    """Handle Batch 21 GET routes; returns True if handled."""
    if path == "/api/v2/auth/whoami":
        principal = getattr(handler, "_principal", None)
        handler._deny() if principal is None else handler._json(principal.to_whoami(), 200)
        return True
    if path == "/api/v2/auth/tokens":
        handler._json({"ok": True, "tokens": list_tokens(data_root=data_root)}, 200)
        return True
    if m_plan := _THREAD_PLAN_RX.fullmatch(path):
        code, payload = _handle_plan_get(m_plan.group(1), sv_module)
        handler._json(payload, code)
        return True
    if m_exp := _THREAD_EXPORT_RX.fullmatch(path):
        code, payload = _handle_export(m_exp.group(1), query, None)
        handler._json(payload, code)
        return True
    if path == "/api/v2/metrics/cache":
        code, payload = _handle_cache_metrics(query)
        handler._json(payload, code)
        return True
    return False


def dispatch_post(handler: Any, path: str, query: dict[str, list[str]], body: dict[str, Any], data_root: Path, sv_module: Any) -> bool:
    """Handle Batch 21 POST routes; returns True if handled."""
    _ = sv_module
    if path == "/api/v2/auth/tokens":
        try:
            handler._json(mint_token(
                scopes=body.get("scopes"), label=body.get("label", ""),
                ttl_sec=body.get("ttlSec", body.get("ttl_sec")),
                session_ids=body.get("sessionIds", body.get("session_ids")), data_root=data_root,
            ), 201)
        except ScopedAuthError as exc:
            handler._json(exc.to_payload(), exc.status)
        return True
    if m_exp := _THREAD_EXPORT_RX.fullmatch(path):
        code, payload = _handle_export(m_exp.group(1), query, body)
        handler._json(payload, code)
        return True
    m_app = _APPROVAL_ALIAS_RX.fullmatch(path)
    if path == "/api/v2/permissions/decide" or m_app:
        req_id = urllib.parse.unquote(m_app.group(1)).strip() if m_app else str(body.get("requestId") or "").strip()
        if not req_id:
            handler._json(_err("invalid_approval", "requestId is required", 400)[1], 400)
            return True
        eff_body = dict(body)
        if m_app and m_app.group(2) in ("allow", "deny") and not eff_body.get("decision"):
            eff_body["decision"] = m_app.group(2)
        from . import permissions as _perm, workbench as _wb
        try:
            code, result = _perm.decide(req_id, eff_body)
        except _wb.Problem as exc:
            handler._json({"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message}, exc.status)
            return True
        if code == 200:
            handler._emit_post_lifecycle_event(f"/api/v2/permissions/requests/{urllib.parse.quote(req_id, safe='')}/decide", eff_body, code, result)
        handler._json(result, code)
        return True
    return False


def dispatch_delete(handler: Any, path: str, query: dict[str, list[str]], data_root: Path) -> bool:
    """Handle Batch 21 DELETE routes; returns True if handled."""
    _ = query
    if m_tok := _AUTH_TOKEN_ITEM_RX.fullmatch(path):
        tid = urllib.parse.unquote(m_tok.group(1)).strip()
        revoked = revoke_token(tid, data_root=data_root)
        handler._json(_err("not_found", "Token not found", 404)[1], 404) if revoked is None else handler._json({"ok": True, "revoked": True, "id": tid, "token": revoked}, 200)
        return True
    return False


def validate_tenant_id(tenant_id: str) -> str:
    """Validate tenant ID (`^[a-z0-9][a-z0-9_-]{0,47}$`), rejecting traversal and unsafe chars."""
    if not isinstance(tenant_id, str) or not _TENANT_ID_RX.fullmatch(tenant_id):
        raise ScopedAuthError("invalid_tenant_id", "tenant_id must match ^[a-z0-9][a-z0-9_-]{0,47}$", 400)
    return tenant_id


def build_tenant_instance_spec(
    tenant_id: str, base_root: Path | str, *, port: int = 0, server_script: Path | str | None = None,
    python_exe: str | None = None, headless: bool = True, parent_pid: int = 0, extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a strictly isolated per-tenant OS process & data-directory launch specification."""
    tid = validate_tenant_id(tenant_id)
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ScopedAuthError("invalid_port", "port must be an integer in 0..65535", 400)
    if isinstance(parent_pid, bool) or not isinstance(parent_pid, int) or parent_pid < 0:
        raise ScopedAuthError("invalid_parent_pid", "parent_pid must be a non-negative integer", 400)
    tenants_root = (Path(base_root).expanduser().resolve() / "tenants").resolve()
    tenant_root = (tenants_root / tid).resolve()
    if tenant_root.parent != tenants_root or not tenant_root.is_relative_to(tenants_root):
        raise ScopedAuthError("invalid_tenant_id", "tenant path escaped tenants root", 400)
    data_dir, ready_file = tenant_root / "data", tenant_root / "ready.json"
    srv = Path(server_script).expanduser().resolve() if server_script else (P.app_root() / "bin" / "server.py").resolve()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("HARNESS_", "MODOT_"))}
    for passthrough in ("HARNESS_GIT", "HARNESS_SANDBOX_PYTHON_ROOT"):
        if val := (os.environ.get(passthrough) or "").strip():
            env[passthrough] = val
    env.update({
        "HARNESS_DATA": str(data_dir), "MODOT_TENANT_ID": tid, "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1",
    })
    for k, v in (extra_env or {}).items():
        if k.upper() == "HARNESS_DATA" and not Path(v).expanduser().resolve().is_relative_to(tenant_root):
            raise ScopedAuthError("tenant_isolation_violation", "HARNESS_DATA must stay within tenant root", 400)
        env[str(k)] = str(v)
    argv = [str(python_exe or sys.executable), "-B", str(srv), "--data-dir", str(data_dir), "--ready-file", str(ready_file), "--port", str(port)]
    if headless:
        argv.append("--headless")
    if parent_pid > 0:
        argv.extend(["--parent-pid", str(parent_pid)])
    return {
        "tenantId": tid, "host": "127.0.0.1", "port": port, "tenantRoot": tenant_root, "dataDir": data_dir,
        "readyFile": ready_file, "tokenFile": data_dir / "api-token",
        "scopedTokensFile": data_dir / "security" / "scoped_tokens.json",
        "env": env, "argv": argv, "headless": bool(headless),
    }


def launch_tenant_server(spec: dict[str, Any], *, timeout: float = 20.0) -> dict[str, Any]:
    """Spawn an isolated tenant server from `build_tenant_instance_spec` and wait until ready."""
    data_dir, ready_file = Path(spec["dataDir"]), Path(spec["readyFile"])
    data_dir.mkdir(parents=True, exist_ok=True)
    _chmod_restrictive(Path(spec["tenantRoot"]), is_dir=True); _chmod_restrictive(data_dir, is_dir=True)
    proc = subprocess.Popen(
        spec["argv"], cwd=str(P.app_root()), env=spec["env"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    deadline, ready_data = time.monotonic() + float(timeout), None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise RuntimeError(f"tenant server exited early (rc={proc.returncode}): {err[-400:] or out[-400:]}")
        if ready_file.is_file():
            try:
                parsed = json.loads(read_text(ready_file))
                if isinstance(parsed, dict) and parsed.get("pid") == proc.pid and parsed.get("baseUrl"):
                    ready_data = parsed; break
            except (OSError, ValueError): pass
        time.sleep(0.05)
    if ready_data is None:
        stop_tenant_server(proc)
        raise TimeoutError(f"tenant server did not publish ready file within {timeout}s")
    token_path = Path(ready_data.get("tokenPath") or spec["tokenFile"])
    return {
        "tenantId": spec["tenantId"], "process": proc, "pid": proc.pid,
        "baseUrl": str(ready_data["baseUrl"]), "port": int(ready_data["port"]),
        "host": str(ready_data.get("host") or "127.0.0.1"), "rootToken": read_text(token_path).strip(),
        "readyFile": ready_file, "tokenFile": token_path, "dataDir": data_dir,
    }


def stop_tenant_server(
    proc: subprocess.Popen | None, *, base_url: str | None = None, root_token: str | None = None, timeout: float = 10.0,
) -> None:
    """Gracefully shut down a launched tenant server process and ensure zero orphan processes."""
    if proc is None:
        return
    try:
        if proc.poll() is None and base_url and root_token:
            req = urllib.request.Request(
                base_url.rstrip("/") + "/api/v2/lifecycle",
                data=json.dumps({"confirm": True, "action": "shutdown", "shutdownServer": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "X-Harness-Token": root_token, "X-Harness-Client-Version": "2"},
                method="POST",
            )
            try:
                with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=5.0): pass
                proc.wait(timeout=min(timeout, 8.0))
            except Exception: pass
        if proc.poll() is None:
            for fn in (proc.terminate, proc.kill):
                try: fn(); proc.wait(timeout=5.0); break
                except Exception: pass
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try: stream.close()
                except OSError: pass
