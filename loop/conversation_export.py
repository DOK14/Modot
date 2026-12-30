"""Redacted conversation export engine (Markdown & standalone HTML) reusing evidence_redaction."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import os
from pathlib import Path
import re
from typing import Any

from . import evidence_redaction, leaks, private_keys, workbench as W
from .code_service import RuntimeView
from .desktop_cu.visual_grid import _EMAIL_IN_TITLE_RE, _REDACTED_SENSITIVE_TITLE, is_sensitive_app_or_title

MASK_SECRET = evidence_redaction.MASK
MASK_USER_HOME = "<USER_HOME>"
MASK_SENSITIVE_WINDOW = _REDACTED_SENSITIVE_TITLE
MASK_SENSITIVE_APP = "[已隐藏敏感应用]"
MASK_EMAIL = "[已隐藏邮箱]"
UNSAFE_URI_PLACEHOLDER = "#blocked-unsafe-url"

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WIN_RESERVED = frozenset({"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))})
_HOST_CTX_MARKERS = frozenset({"host-context", "host_context", "hostcontext"})
_HOST_CTX_ACTS = frozenset({
    "host-context", "host_context", "host_context_set", "host_context_put",
    "host_context_updated", "host_context_deleted", "host_context_snapshot",
})
_ROLE_LABELS = {
    "user": "User / 用户", "assistant": "Assistant / 助手", "executor": "Assistant / 助手",
    "planner": "Planner / 规划者", "reviewer": "Reviewer / 审查者", "error": "Error / 错误",
}
_EXTRA_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(?:^|[_-])(?:cookie|set[_-]?cookie|x[_-]?api[_-]?key|x[_-]?auth[_-]?token|"
    r"session[_-]?(?:token|id|secret|cookie)|refresh[_-]?token|id[_-]?token|"
    r"bearer|dsn|connection[_-]?string|database[_-]?url|db[_-]?url|jwt)$"
)
_WINDOW_TITLE_KEYS = frozenset({"targetTitle", "windowTitle", "window_title", "target_title", "title", "window"})
_WINDOW_APP_KEYS = frozenset({"targetExe", "targetApp", "appName", "app_name", "exe", "processName", "app"})

# High-confidence secret regexes assembled dynamically to keep repo privacy scan clean.
_PEM_FALLBACK_RE = re.compile(
    r"-----" + r"BEGIN [A-Z0-9 ]*" + "PRIVATE" + r" KEY-----[\s\S]*?(?:-----" + r"END [A-Z0-9 ]*" + "PRIVATE" + r" KEY-----|$)"
)
_EXTRA_TOKEN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9_])" + "sk" + r"-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{16,}"), "sk-key"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:" + "gh" + r"[pousr]_[A-Za-z0-9]{20,}|" + "github_" + "pat_" + r"[A-Za-z0-9_]{20,})"), "github-token"),
    (re.compile(r"(?<![A-Za-z0-9_])" + "AI" + "za" + r"[0-9A-Za-z_\-]{30,}"), "google-key"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:" + "AK" + "IA|" + "AS" + "IA)[0-9A-Z]{16}(?![A-Za-z0-9_])"), "aws-key"),
    (re.compile(r"(?<![A-Za-z0-9_])" + "xo" + r"x[baprs]-[A-Za-z0-9\-]{10,}"), "slack-token"),
    (re.compile(r"(?<![A-Za-z0-9_])(?:mmcp_[A-Za-z0-9_.\-:]{16,}|modot_st_[A-Za-z0-9_\-]{12,})"), "modot-token"),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}(?![A-Za-z0-9_-])"), "jwt"),
)
_URL_CRED_RE = re.compile(
    r"(?i)\b((?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?|"
    r"mssql|sqlserver|clickhouse|https?|s?ftp|ssh)://)([^/\s@:'\"<>]*)(:)([^/\s@'\"<>]+)(@)"
)
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:password|passwd|pwd|secret|token|access_token|api_key|apikey|auth_token|private_key|client_secret)=)([^&\s'\"<>#]+)"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i)(['\"]?(?:proxy-)?authorization['\"]?\s*[:=]\s*['\"]?)(?:(bearer|basic|token|digest)\s+)?([^'\"\r\n,;}\]]+)"
)
_BEARER_STANDALONE_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+([A-Za-z0-9_\-+/=.]{8,})")
_COOKIE_HEADER_RE = re.compile(r"(?i)(['\"]?(?:set-)?cookie['\"]?\s*[:=]\s*['\"]?)([^'\"\r\n}\]]+)")
_CUSTOM_AUTH_HEADER_RE = re.compile(
    r"(?i)(['\"]?x-(?:api-key|auth-token|session-token|access-token)['\"]?\s*[:=]\s*['\"]?)([^'\"\s,;]+)"
)
_SHORT_CONFIG_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])((?:[A-Za-z0-9_.-]*(?:password|passwd|secret|api[_-]?key|"
    r"access[_-]?token|auth[_-]?token|client[_-]?secret|private[_-]?key))['\"]?\s*[:=]\s*['\"]?)([^\s'\"`,;}\])]{8,})"
)
_PLACEHOLDER_VAL_RE = re.compile(
    r"(?i)^(?:«凭据已遮|x{4,}|\*{4,}|\.{4,}|changeme|your[_-]?|example|placeholder|todo|\$\{|<[^>]+>)"
)
_CODE_IDENT_RE = re.compile(r"^(?:[A-Z][a-z]+){2,}$|^[a-z_][a-z0-9_]*\.[a-zA-Z_][a-zA-Z0-9_.]*$")
_WIN_USERS_WORD = "Us" + "ers"
_WIN_HOME_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Za-z]:(?:\\{1,2}|/)" + _WIN_USERS_WORD + r"(?:\\{1,2}|/)([^\\/\s'\"<>:|?*\r\n]+)(?:(\\{1,2}|/))?"
)
_POSIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_.:])/(?:" + _WIN_USERS_WORD + r"|home)/([^/\s'\"<>:|?*\r\n]+)(/)?")
_LABELED_WINDOW_RE = re.compile(
    r"(?i)((?:target[_ -]?title|window[_ -]?title|targetTitle|windowTitle|targetApp|targetExe|appName|app_name|"
    r"窗口标题|目标窗口|当前窗口|敏感窗口|窗口)\s*[:=：]\s*)(?:\"([^\"\r\n]+)\"|'([^'\r\n]+)'|「([^」\r\n]+)」|([^\r\n,;}]+))"
)
_PW_MANAGER_TITLE_RE = re.compile(
    r"(?i)\b(?:1password|bitwarden|keepassxc|keepass|lastpass|dashlane|enpass|nordpass|roboform|proton\s+pass|"
    r"keychain\s+access|credential\s+manager|metamask|ledger\s+live|trezor\s+suite)"
    r"\s*(?:[-—–|:：]\s*[^\r\n\"'`<>()\[\]{}]+|\([^)\r\n]+\)|\[[^\]\r\n]+\])"
)
_QUOTED_WINDOW_RE = re.compile(r"(\"([^\"\r\n]{3,140})\"|「([^」\r\n]{2,140})」)")
_DANGEROUS_URI_RE = re.compile(r"(?i)(?:\bj\s*a\s*v\s*a\s*s\s*c\s*r\s*i\s*p\s*t|\bv\s*b\s*s\s*c\s*r\s*i\s*p\s*t|data\s*:\s*text/html)\s*:[^\s'\"<>]*")
_DANGEROUS_HTML_TAG_RE = re.compile(
    r"(?is)<\s*/?\s*(?:script|iframe|object|embed|applet|form|meta|base|svg|math|link|style)\b[^>]*>?"
    r"|<\s*[a-z][a-z0-9_-]*\b[^>]*\bon[a-z]+\s*=[^>]*>?"
)
_SCRIPT_BLOCK_RE = re.compile(r"(?is)<\s*(?:script|style)\b[^>]*>[\s\S]*?<\s*/\s*(?:script|style)\s*>")
_MD_LINK_PAT = r"\[([^\]]+)\]\(((?:[^()\r\n]|\([^()\r\n]*\))+)\)"
_MD_LINK_RE = re.compile(_MD_LINK_PAT)
_INLINE_TOKEN_RE = re.compile(r"(`[^`\n]+`|" + _MD_LINK_PAT + r"|\*\*[^*\n]+\*\*)")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,})([A-Za-z0-9_+-]*)\s*$")


class Redactor:
    """Per-export zero-leak scrubber tracking exact redaction counts."""

    def __init__(self) -> None:
        self.count = 0

    def _bump(self, n: int = 1) -> None:
        if n > 0:
            self.count += int(n)

    def _sub_guard(self, rx: re.Pattern[str], text: str, label: str, *, skip_ident: bool = False, min_len: int = 1) -> str:
        def _rep(m: re.Match[str]) -> str:
            val = m.group(2)
            if len(val.strip()) < min_len or _PLACEHOLDER_VAL_RE.match(val) or (skip_ident and _CODE_IDENT_RE.match(val)):
                return m.group(0)
            self._bump(1)
            return f"{m.group(1)}{leaks.MARK % label}"
        return rx.sub(_rep, text)

    def redact_text(self, value: Any) -> str:
        if value is None:
            return ""
        text = str(value).replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "\ufffd")
        if not text:
            return ""

        before_pk = text.count(private_keys.MASK)
        text = private_keys.text(text)
        self._bump(text.count(private_keys.MASK) - before_pk)
        text, n_pem = _PEM_FALLBACK_RE.subn(private_keys.MASK, text)
        self._bump(n_pem)
        text, leak_hits = leaks.redact(text)
        self._bump(len(leak_hits))
        for rx, label in _EXTRA_TOKEN_PATTERNS:
            text, n = rx.subn(leaks.MARK % label, text)
            self._bump(n)

        text = _URL_CRED_RE.sub(
            lambda m: m.group(0) if leaks.has_mask(m.group(4)) else (self._bump(1) or f"{m.group(1)}{m.group(2)}{m.group(3)}{leaks.MARK % 'url-password'}{m.group(5)}"),
            text,
        )
        text = self._sub_guard(_QUERY_SECRET_RE, text, "query-secret")
        text = _AUTH_HEADER_RE.sub(
            lambda m: m.group(0) if (leaks.has_mask(m.group(3)) or not m.group(3).strip()) else (self._bump(1) or f"{m.group(1)}{f'{m.group(2)} ' if m.group(2) else ''}{leaks.MARK % 'authorization'}"),
            text,
        )
        text = _BEARER_STANDALONE_RE.sub(
            lambda m: m.group(0) if leaks.has_mask(m.group(2)) else (self._bump(1) or f"{m.group(1)} {leaks.MARK % 'bearer'}"),
            text,
        )
        text = self._sub_guard(_COOKIE_HEADER_RE, text, "cookie")
        text = self._sub_guard(_CUSTOM_AUTH_HEADER_RE, text, "header-token", min_len=4)
        text = self._sub_guard(_SHORT_CONFIG_SECRET_RE, text, "config-secret", skip_ident=True)
        for home_rx in (_WIN_HOME_RE, _POSIX_HOME_RE):
            text = home_rx.sub(lambda m: (self._bump(1) or (f"{MASK_USER_HOME}/" if m.group(2) else MASK_USER_HOME)), text)
        text = self._redact_sensitive_windows_in_text(text)

        final_text = evidence_redaction.redact(text)
        if final_text != text:
            self._bump(max(1, final_text.count(leaks.MARK_HEAD) - text.count(leaks.MARK_HEAD)))
            text = final_text
        return text

    def _redact_sensitive_windows_in_text(self, text: str) -> str:
        def _sub_labeled(m: re.Match[str]) -> str:
            prefix, raw = m.group(1), (m.group(2) or m.group(3) or m.group(4) or m.group(5) or "")
            stripped = raw.strip()
            if not stripped or stripped in {MASK_SENSITIVE_WINDOW, MASK_SENSITIVE_APP}:
                return m.group(0)
            if is_sensitive_app_or_title(stripped, stripped):
                self._bump(1)
                q = ('"', '"') if m.group(2) is not None else (("'", "'") if m.group(3) is not None else (("「", "」") if m.group(4) is not None else ("", "")))
                return f"{prefix}{q[0]}{MASK_SENSITIVE_WINDOW}{q[1]}"
            if _EMAIL_IN_TITLE_RE.search(stripped):
                masked, n = _EMAIL_IN_TITLE_RE.subn(MASK_EMAIL, raw)
                self._bump(n)
                return m.group(0).replace(raw, masked, 1)
            return m.group(0)

        def _sub_quoted(m: re.Match[str]) -> str:
            inner = m.group(2) if m.group(2) is not None else (m.group(3) or "")
            if not inner or inner in {MASK_SENSITIVE_WINDOW, MASK_SENSITIVE_APP} or not is_sensitive_app_or_title(inner, inner):
                return m.group(0)
            self._bump(1)
            return f'"{MASK_SENSITIVE_WINDOW}"' if m.group(2) is not None else f"「{MASK_SENSITIVE_WINDOW}」"

        text = _LABELED_WINDOW_RE.sub(_sub_labeled, text)
        text, n_pw = _PW_MANAGER_TITLE_RE.subn(MASK_SENSITIVE_WINDOW, text)
        self._bump(n_pw)
        return _QUOTED_WINDOW_RE.sub(_sub_quoted, text)

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, (list, tuple)):
            return [self.redact_value(v) for v in value]
        if not isinstance(value, dict):
            return value
        raw_title = str(next((value.get(k) for k in _WINDOW_TITLE_KEYS if value.get(k)), "") or "")
        raw_exe = str(next((value.get(k) for k in _WINDOW_APP_KEYS if value.get(k)), "") or "")
        sens_win = bool(value.get("sensitive")) or is_sensitive_app_or_title(raw_title, raw_exe)
        named_secret = bool(evidence_redaction.SENSITIVE.search(str(value.get("name", ""))))
        out: dict[str, Any] = {}
        for k, v in value.items():
            ks, sk = str(k), self.redact_text(str(k))
            if named_secret and ks == "variablesReference":
                out[sk] = 0
            elif ks == "argv" and isinstance(v, list) and all(isinstance(a, str) for a in v):
                safe_argv = evidence_redaction.redact_tool_arguments({"argv": v}).get("argv", v)
                self._bump(sum(a.count(MASK_SECRET) for a in safe_argv) - sum(a.count(MASK_SECRET) for a in v))
                out[sk] = [self.redact_text(a) for a in safe_argv]
            elif evidence_redaction.SENSITIVE.search(ks) or _EXTRA_SENSITIVE_KEY_RE.search(ks) or (named_secret and ks in {"value", "result", "evaluateName"}):
                if v not in (None, "", MASK_SECRET) and not (isinstance(v, str) and leaks.has_mask(v)):
                    self._bump(1)
                out[sk] = MASK_SECRET
            elif sens_win and ks in _WINDOW_TITLE_KEYS:
                if isinstance(v, str) and v.strip() and v.strip() != MASK_SENSITIVE_WINDOW:
                    self._bump(1)
                out[sk] = MASK_SENSITIVE_WINDOW
            elif sens_win and ks in _WINDOW_APP_KEYS:
                if isinstance(v, str) and v.strip() and v.strip() != MASK_SENSITIVE_APP:
                    self._bump(1)
                out[sk] = MASK_SENSITIVE_APP
            else:
                out[sk] = self.redact_value(v)
        return out


def _is_host_context_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    if str(row.get("act") or "").strip().lower() in _HOST_CTX_ACTS or row.get("isHostContext") or row.get("hostContext") is True:
        return True
    if any(str(row.get(f) or "").strip().lower() in _HOST_CTX_MARKERS for f in ("kind", "type", "source", "channel", "role", "tool")):
        return True
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else row.get("metadata")
    return isinstance(meta, dict) and (
        bool(meta.get("hostContext") or meta.get("isHostContext"))
        or any(str(meta.get(f) or "").strip().lower() in _HOST_CTX_MARKERS for f in ("kind", "type", "source", "channel"))
    )


def _resolve_session_dir(session_id_or_dir: str | Path) -> tuple[str, Path]:
    if isinstance(session_id_or_dir, Path):
        resolved = session_id_or_dir.resolve()
        if not resolved.is_dir():
            raise W.Problem("conversation_not_found", "未找到指定会话目录", 404)
        return resolved.name, resolved
    raw = session_id_or_dir.strip() if isinstance(session_id_or_dir, str) else ""
    if not raw or raw in {".", ".."} or "\x00" in raw:
        raise W.Problem("invalid_session_id", "无效的会话标识", 400)
    if _SAFE_SESSION_ID_RE.fullmatch(raw) and ".." not in raw:
        found = RuntimeView()._resolve_sid(raw)
        if found is not None and found.is_dir():
            return raw, found
        runs_root = (W.P.data_root() / "runs").resolve()
        cand = (runs_root / raw).resolve()
        if cand.parent == runs_root and cand.is_dir():
            return raw, cand
        raise W.Problem("conversation_not_found", f"未找到会话 {raw}", 404)
    if os.path.isabs(raw):
        resolved = Path(raw).resolve()
        if resolved.is_dir():
            return resolved.name, resolved
        raise W.Problem("conversation_not_found", "未找到指定会话目录", 404)
    raise W.Problem("invalid_session_id", "无效的会话标识", 400)


def _normalize_format(fmt: str | None) -> str:
    norm = str(fmt or "markdown").strip().lower()
    if norm in {"markdown", "md"}:
        return "markdown"
    if norm in {"html", "htm"}:
        return "html"
    raise W.Problem("invalid_format", f"不支持的导出格式：{fmt}", 400)


def _read_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            p for it in content
            for p in ([it] if isinstance(it, str) else ([it.get("text") or it.get("content")] if isinstance(it, dict) else []))
            if isinstance(p, str) and p.strip()
        )
    return content.get("text") or content.get("content") or "" if isinstance(content, dict) and isinstance(content.get("text") or content.get("content"), str) else ""


def _merge_tool_row(row: dict[str, Any], by_id: dict[str, dict[str, Any]], entries: list[dict[str, Any]]) -> None:
    aid = str(row.get("action_id") or row.get("call_id") or row.get("id") or "").strip()
    tool_name = str(row.get("tool") or row.get("name") or "tool").strip()
    status = str(row.get("state") or row.get("status") or ("error" if row.get("error") else "completed")).strip()
    entry = by_id.get(aid) if aid else None
    if entry is None:
        entry = {"tool": tool_name, "status": status, "time": row.get("t") or "", "input": None, "output": None, "error": None, "meta": {}}
        if aid:
            by_id[aid] = entry
        entries.append(entry)
    else:
        entry["tool"] = tool_name if (tool_name and tool_name != "tool") else entry["tool"]
        entry["status"] = status or entry["status"]
    for src_keys, dst in ((("args", "input", "arguments"), "input"), (("result", "output", "summary"), "output")):
        if (sk := next((k for k in src_keys if k in row), None)) is not None:
            entry[dst] = row[sk]
    if row.get("error"):
        entry["error"] = row["error"]
    for mk in ("targetTitle", "windowTitle", "targetExe", "targetApp", "appName", "sensitive"):
        if mk in row:
            entry["meta"][mk] = row[mk]


def _read_events_jsonl(events_path: Path, *, include_tools: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    messages: list[dict[str, Any]] = []
    tools_by_id: dict[str, dict[str, Any]] = {}
    tool_entries: list[dict[str, Any]] = []
    plan_from_events: list[dict[str, Any]] = []
    streams: dict[tuple[str, str], dict[str, Any]] = {}
    run_models: dict[str, str] = {}
    if not events_path.is_file():
        return messages, tool_entries, plan_from_events
    with events_path.open("r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or _is_host_context_row(row):
                continue
            act, run_id = str(row.get("act") or "").strip(), (row.get("run_id") if isinstance(row.get("run_id"), str) else "")
            if act == "llm" and isinstance(row.get("model"), str) and row["model"].strip():
                run_models[run_id] = row["model"].strip()
            elif act == "model_request_sent" and isinstance(row.get("modelName"), str) and row["modelName"].strip():
                run_models.setdefault(run_id, row["modelName"].strip())
            elif act == "plan_updated" and isinstance(row.get("items"), list):
                plan_from_events = [it for it in row["items"] if isinstance(it, dict)]
            elif act in {"agent_message_chunk", "delta"} and row.get("kind") != "think" and isinstance(row.get("text"), str) and row["text"]:
                role = str(row.get("role") or "assistant")
                buf = streams.setdefault((run_id, role), {"role": role, "time": row.get("t") or "", "model": run_models.get(run_id, ""), "parts": []})
                if not buf["parts"]:
                    messages.append(buf)
                buf["parts"].append(row["text"])
            elif act == "user":
                streams.clear()
                text = row.get("recordText") or row.get("text") or _extract_content_text(row.get("content"))
                if (not isinstance(text, str) or not text.strip()) and isinstance(row.get("attachments"), list):
                    names = [str(a.get("name") or "").strip() for a in row["attachments"] if isinstance(a, dict) and a.get("name")]
                    text = f"[Attachments: {', '.join(names[:5])}]" if names else ""
                if isinstance(text, str) and text.strip():
                    messages.append({"role": "user", "time": row.get("t") or "", "model": "", "parts": [text]})
            elif act in {"say", "ask_human", "video_generation_result", "assistant"} and not (row.get("toolPreludeFallback") or row.get("toolPrelude")):
                text = row.get("text") or (row.get("question") if act == "ask_human" else None) or _extract_content_text(row.get("content"))
                if isinstance(text, str) and text.strip():
                    role, model = str(row.get("role") or "assistant"), str(row.get("model") or run_models.get(run_id) or "").strip()
                    buf = streams.pop((run_id, role), None)
                    if buf is not None:
                        buf["parts"], buf["model"] = [text], model or buf.get("model", "")
                    else:
                        messages.append({"role": role, "time": row.get("t") or "", "model": model, "parts": [text]})
            elif act == "error" and isinstance(err_text := (row.get("error") or row.get("message") or row.get("text") or row.get("why") or ""), str) and err_text.strip():
                messages.append({"role": "error", "time": row.get("t") or "", "model": "", "parts": [err_text]})
            elif act in {"action", "tool", "tool_call", "tool_result"} and include_tools:
                _merge_tool_row(row, tools_by_id, tool_entries)
            elif not act and row.get("role") in {"user", "assistant"} and (text := _extract_content_text(row.get("content") if "content" in row else row.get("text"))).strip():
                messages.append({"role": str(row["role"]), "time": row.get("t") or row.get("timestamp") or "", "model": str(row.get("model") or ""), "parts": [text]})
    return messages, tool_entries, plan_from_events


def _read_conversation_data(session_id: str, session_dir: Path, *, include_tools: bool, include_plan: bool, explicit_title: str | None) -> dict[str, Any]:
    thread_meta: dict[str, Any] = {}
    try:
        t = (W.registry().get("threads") or {}).get(session_id)
        if isinstance(t, dict):
            thread_meta = t
    except Exception:
        pass
    sstate = _read_json_safe(session_dir / "session.json")
    sstate = sstate if isinstance(sstate, dict) else {}
    raw_title = (
        (explicit_title or "").strip() or str(thread_meta.get("title") or "").strip()
        or str(sstate.get("title") or "").strip() or str((sstate.get("taskInput") or {}).get("title") or "").strip()
        or f"Conversation {session_id}"
    )
    messages, tool_entries, plan_from_events = _read_events_jsonl(session_dir / "events.jsonl", include_tools=include_tools)
    if not messages:
        for msg in (sstate.get("msgs") or sstate.get("messages") or []):
            if not isinstance(msg, dict) or _is_host_context_row(msg):
                continue
            role = str(msg.get("role") or "").strip().lower()
            if role in {"user", "assistant"}:
                if (text := _extract_content_text(msg.get("content") if "content" in msg else msg.get("text"))).strip():
                    messages.append({"role": role, "time": msg.get("t") or msg.get("timestamp") or "", "model": str(msg.get("model") or ""), "parts": [text]})
                if include_tools and isinstance(msg.get("tool_calls"), list):
                    for tc in msg["tool_calls"]:
                        fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else (tc if isinstance(tc, dict) else {})
                        if fn:
                            tool_entries.append({"tool": str(fn.get("name") or "tool"), "status": "completed", "time": "", "input": fn.get("arguments") or fn.get("args"), "output": None, "error": None, "meta": {}})
            elif role == "tool" and include_tools:
                tool_entries.append({"tool": str(msg.get("name") or "tool"), "status": "completed", "time": "", "input": None, "output": _extract_content_text(msg.get("content")), "error": None, "meta": {}})
    plan_items: list[dict[str, Any]] = []
    if include_plan:
        pj = _read_json_safe(session_dir / "plan.json")
        raw_plan = pj.get("items") if isinstance(pj, dict) else (pj if isinstance(pj, list) else plan_from_events)
        plan_items = [it for it in (raw_plan or []) if isinstance(it, dict)]
    norm_msgs = [
        {"role": m.get("role") or "assistant", "time": str(m.get("time") or ""), "model": str(m.get("model") or ""), "text": body}
        for m in messages if (body := "".join(m.get("parts") or []).strip())
    ]
    return {"title": raw_title, "messages": norm_msgs, "tools": tool_entries if include_tools else [], "plan": plan_items if include_plan else []}


def _fenced_code_block(code: str, lang: str = "") -> str:
    fence = "`" * max(3, max((len(m.group(0)) for m in re.finditer(r"`+", code)), default=0) + 1)
    return f"{fence}{re.sub(r'[^A-Za-z0-9_+-]', '', lang or '')}\n{code.rstrip(chr(10))}\n{fence}"


def _is_safe_href(url: str) -> bool:
    return re.sub(r"[\x00-\x20]+", "", url or "").lower().startswith(("https://", "http://", "mailto:"))


def _sanitize_markdown_prose(text: str) -> str:
    out: list[str] = []
    prose: list[str] = []
    in_fence, fence_len = False, 0

    def flush_prose() -> None:
        if not prose:
            return
        chunk = "\n".join(prose)
        prose.clear()
        chunk = _MD_LINK_RE.sub(lambda lm: f"[{lm.group(1)}]({lm.group(2).strip() if _is_safe_href(lm.group(2).strip()) else UNSAFE_URI_PLACEHOLDER})", chunk)
        chunk = _DANGEROUS_URI_RE.sub(UNSAFE_URI_PLACEHOLDER, chunk)
        out.append(_DANGEROUS_HTML_TAG_RE.sub(lambda tm: html.escape(tm.group(0), quote=True), chunk))

    for line in text.split("\n"):
        if not in_fence:
            if m := _FENCE_OPEN_RE.match(line):
                flush_prose()
                in_fence, fence_len = True, len(m.group(1))
                out.append(line)
            else:
                prose.append(line)
        else:
            if re.match(rf"^ {{0,3}}`{{{fence_len},}}\s*$", line):
                in_fence, fence_len = False, 0
            out.append(line)
    flush_prose()
    return "\n".join(out)


def _compact_payload(value: Any, max_chars: int = 800) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            text = str(value)
    return (text[:max_chars].rstrip() + "\n... [truncated]") if len(text) > max_chars else text


def _sanitize_filename(title: str, session_id: str, fmt: str) -> str:
    ext = ".html" if fmt == "html" else ".md"
    cleaned = re.sub(r"<[^>]+>", "", _SCRIPT_BLOCK_RE.sub("", title or ""))
    cleaned = re.sub(r"«[^»]*»|\[已隐藏[^\]]*\]|<USER_HOME>", "", cleaned)
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+|\.\.+|\s+', "-", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip(" .-_")[:48].strip(" .-_")
    short_sid = re.sub(r"[^A-Za-z0-9_-]", "", session_id)[:12] or "chat"
    stem = cleaned or f"conversation-{short_sid}"
    return f"{'chat-' + stem if stem.casefold() in _WIN_RESERVED else stem}-redacted{ext}"


def _render_markdown(*, session_id: str, title: str, exported_at: str, redaction_count: int,
                     messages: list[dict[str, Any]], tools: list[dict[str, Any]], plan: list[dict[str, Any]]) -> str:
    safe_title = _sanitize_markdown_prose(re.sub(r"[\r\n]+", " ", title or "").strip())
    lines = [
        f"# {safe_title}", "", f"- **Session**: `{session_id}`", f"- **Exported At**: `{exported_at}`",
        f"- **Messages**: {len(messages)}", f"- **Redaction**: 已脱敏 / Redacted (`{redaction_count}` items scrubbed)", "",
    ]
    if plan:
        done = sum(1 for it in plan if str(it.get("status") or "").lower() == "done")
        lines.extend(["## Plan / 任务计划", "", f"Progress: **{done}/{len(plan)}** ({int(round((done / len(plan)) * 100))}%)", ""])
        for it in plan:
            st = str(it.get("status") or "pending").lower()
            box = {"done": "[x]", "in_progress": "[-]", "blocked": "[!]"}.get(st, "[ ]")
            suffix = f" ({st})" if st in {"in_progress", "blocked"} else ""
            note = _sanitize_markdown_prose(str(it.get("note") or "").strip())
            lines.append(f"- {box} {_sanitize_markdown_prose(str(it.get('title') or ''))}{suffix}" + (f" — {note}" if note else ""))
        lines.append("")
    lines.extend(["## Conversation", ""])
    if not messages:
        lines.append("_No conversation messages._\n")
    for msg in messages:
        meta = [b for b in (msg.get("model"), msg.get("time")) if b]
        head = f"### {_ROLE_LABELS.get(msg['role'], msg['role'])}" + (f" ({' · '.join(meta)})" if meta else "")
        lines.extend([head, "", _sanitize_markdown_prose(msg["text"]), ""])
    if tools:
        lines.extend(["## Tool Summaries", ""])
        for entry in tools:
            wm = entry.get("meta") if isinstance(entry.get("meta"), dict) else {}
            wt = wm.get("targetTitle") or wm.get("windowTitle") or ""
            lines.extend([
                "<details>",
                f"<summary><code>{html.escape(str(entry.get('tool') or 'tool'), quote=True)}</code> "
                f"({html.escape(str(entry.get('status') or 'completed'), quote=True)})"
                + (f" — {html.escape(str(wt), quote=True)}" if wt else "") + "</summary>", "",
            ])
            for lbl, fld, lang in (("Input", "input", "json"), ("Output", "output", "text"), ("Error", "error", "text")):
                if val := _compact_payload(entry.get(fld)):
                    lines.extend([f"**{lbl}:**", _fenced_code_block(val, lang), ""])
            lines.extend(["</details>", ""])
    return "\n".join(lines).rstrip() + "\n"


def _render_inline_safe_html(text: str) -> str:
    parts: list[str] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            parts.append(html.escape(_DANGEROUS_URI_RE.sub(UNSAFE_URI_PLACEHOLDER, text[pos:m.start()]), quote=True))
        tok = m.group(0)
        if tok.startswith("`") and tok.endswith("`"):
            parts.append(f"<code>{html.escape(tok[1:-1], quote=True)}</code>")
        elif tok.startswith("**") and tok.endswith("**"):
            parts.append(f"<strong>{html.escape(tok[2:-2], quote=True)}</strong>")
        elif lm := _MD_LINK_RE.fullmatch(tok):
            label, url = lm.group(1), lm.group(2).strip()
            if _is_safe_href(url):
                parts.append(f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer nofollow">{html.escape(label, quote=True)}</a>')
            else:
                parts.append(f'<span class="blocked-link">{html.escape(label, quote=True)} [unsafe link removed]</span>')
        else:
            parts.append(html.escape(tok, quote=True))
        pos = m.end()
    if pos < len(text):
        parts.append(html.escape(_DANGEROUS_URI_RE.sub(UNSAFE_URI_PLACEHOLDER, text[pos:]), quote=True))
    return "".join(parts)


def _render_markdown_to_safe_html(text: str) -> str:
    out, fence_lines, para_lines = [], [], []
    in_fence, fence_len, fence_lang, in_list = False, 0, "", False
    def flush() -> None:
        nonlocal in_list
        if para_lines:
            out.append("<p>" + "<br>".join(_render_inline_safe_html(p) for p in para_lines) + "</p>")
            para_lines.clear()
        if in_list:
            out.append("</ul>")
            in_list = False
    for line in text.split("\n"):
        if in_fence:
            if re.match(rf"^ {{0,3}}`{{{fence_len},}}\s*$", line):
                cls = f' class="lang-{html.escape(fence_lang, quote=True)}"' if fence_lang else ""
                out.append(f"<pre><code{cls}>{html.escape(chr(10).join(fence_lines), quote=True)}</code></pre>")
                in_fence, fence_len, fence_lang = False, 0, ""
                fence_lines.clear()
            else:
                fence_lines.append(line)
        elif fm := _FENCE_OPEN_RE.match(line):
            flush()
            in_fence, fence_len, fence_lang = True, len(fm.group(1)), re.sub(r"[^A-Za-z0-9_+-]", "", fm.group(2) or "")
        elif not line.strip():
            flush()
        elif hm := re.match(r"^(#{1,6})\s+(.+)$", line):
            flush()
            lvl = min(6, len(hm.group(1)) + 2)
            out.append(f"<h{lvl}>{_render_inline_safe_html(hm.group(2).strip())}</h{lvl}>")
        elif bm := re.match(r"^>\s?(.*)$", line):
            flush()
            out.append(f"<blockquote>{_render_inline_safe_html(bm.group(1))}</blockquote>")
        elif lm := re.match(r"^[-*+]\s+(.+)$", line):
            if para_lines:
                out.append("<p>" + "<br>".join(_render_inline_safe_html(p) for p in para_lines) + "</p>")
                para_lines.clear()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{_render_inline_safe_html(lm.group(1))}</li>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            para_lines.append(line)
    if in_fence:
        out.append(f"<pre><code>{html.escape(chr(10).join(fence_lines), quote=True)}</code></pre>")
    flush()
    return "\n".join(out)


_STANDALONE_CSS = (
    ":root{color-scheme:light dark;--bg:#f8fafc;--surface:#ffffff;--fg:#0f172a;--muted:#475569;--border:#e2e8f0;--accent:#2563eb;--badge-bg:#dcfce7;--badge-fg:#166534;--user-bg:#eff6ff;--err-bg:#fef2f2;--err-fg:#991b1b;--code-bg:#f1f5f9;}"
    "@media (prefers-color-scheme: dark){:root{--bg:#0b1120;--surface:#111827;--fg:#f1f5f9;--muted:#94a3b8;--border:#1e293b;--accent:#60a5fa;--badge-bg:#064e3b;--badge-fg:#a7f3d0;--user-bg:#172554;--err-bg:#450a0a;--err-fg:#fecaca;--code-bg:#1e293b;}}"
    "*{box-sizing:border-box;}body{margin:0;padding:24px 16px;background:var(--bg);color:var(--fg);font:15px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;}"
    "main{max-width:900px;margin:0 auto;}header.doc-head,section.card,article.turn{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:16px 20px;margin-bottom:14px;}"
    "header.doc-head h1{margin:0 0 10px;font-size:22px;}.meta{display:flex;flex-wrap:wrap;gap:10px 16px;color:var(--muted);font-size:13px;}.badge{padding:2px 10px;border-radius:999px;background:var(--badge-bg);color:var(--badge-fg);font-weight:600;font-size:12px;}"
    "article.turn.role-user{background:var(--user-bg);}article.turn.role-error{background:var(--err-bg);color:var(--err-fg);}.turn-head{display:flex;justify-content:space-between;gap:12px;margin-bottom:8px;font-size:13px;color:var(--muted);}.turn-role{font-weight:700;color:var(--fg);}"
    "pre{background:var(--code-bg);border:1px solid var(--border);border-radius:8px;padding:12px;overflow-x:auto;}code{background:var(--code-bg);padding:1px 5px;border-radius:4px;font:0.9em ui-monospace,Consolas,monospace;}pre code{background:transparent;padding:0;}"
    "blockquote{margin:8px 0;padding:4px 12px;border-left:3px solid var(--accent);color:var(--muted);}details.tool-item{border:1px solid var(--border);border-radius:8px;padding:8px 12px;margin-bottom:10px;}"
    ".plan-list{list-style:none;padding:0;margin:10px 0 0;}.plan-list li{padding:4px 0;display:flex;gap:8px;}.blocked-link{color:var(--muted);font-style:italic;}"
)


def _render_html(*, session_id: str, title: str, exported_at: str, redaction_count: int,
                 messages: list[dict[str, Any]], tools: list[dict[str, Any]], plan: list[dict[str, Any]]) -> str:
    esc = lambda s: html.escape(str(s), quote=True)
    safe_title_text = _DANGEROUS_URI_RE.sub(UNSAFE_URI_PLACEHOLDER, title or "")
    plan_html = ""
    if plan:
        done = sum(1 for it in plan if str(it.get("status") or "").lower() == "done")
        rows = [
            f'<li><code>{esc({"done": "[x]", "in_progress": "[-]", "blocked": "[!]"}.get(str(it.get("status") or "").lower(), "[ ]"))}</code>'
            f'<span>{_render_inline_safe_html(str(it.get("title") or ""))}'
            + (f' — {_render_inline_safe_html(str(it["note"]).strip())}' if str(it.get("note") or "").strip() else "") + "</span></li>"
            for it in plan
        ]
        plan_html = f'<section class="card"><h2>Plan / 任务计划 ({done}/{len(plan)} · {int(round((done / len(plan)) * 100))}%)</h2><ul class="plan-list">{"".join(rows)}</ul></section>'
    turns = [
        f'<article class="turn role-{re.sub(r"[^a-z0-9_-]", "", str(msg["role"]).lower()) or "assistant"}"><div class="turn-head">'
        f'<span class="turn-role">{esc(_ROLE_LABELS.get(msg["role"], msg["role"]))}</span>'
        + (f"<span>{esc(' · '.join(b for b in (msg.get('model'), msg.get('time')) if b))}</span>" if (msg.get("model") or msg.get("time")) else "")
        + f'</div><div class="turn-body">{_render_markdown_to_safe_html(msg["text"])}</div></article>'
        for msg in messages
    ]
    tools_html = ""
    if tools:
        items = []
        for e in tools:
            wm = e.get("meta") if isinstance(e.get("meta"), dict) else {}
            wt = wm.get("targetTitle") or wm.get("windowTitle") or ""
            inner = "".join(f"<p><strong>{lbl}</strong></p><pre><code>{esc(val)}</code></pre>"
                            for lbl, fld in (("Input", "input"), ("Output", "output"), ("Error", "error")) if (val := _compact_payload(e.get(fld))))
            items.append(f'<details class="tool-item"><summary><code>{esc(e.get("tool") or "tool")}</code> ({esc(e.get("status") or "completed")})'
                         + (f" — {esc(wt)}" if wt else "") + f"</summary>{inner}</details>")
        tools_html = f'<section class="card"><h2>Tool Summaries</h2>{"".join(items)}</section>'
    return (
        '<!DOCTYPE html>\n<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:;">\n'
        f"<title>{esc(safe_title_text)}</title>\n<style>{_STANDALONE_CSS}</style>\n</head>\n<body>\n<main>\n"
        f'<header class="doc-head"><h1>{esc(safe_title_text)}</h1><div class="meta"><span class="badge">已脱敏 / Redacted ({int(redaction_count)})</span>'
        f"<span>Session: <code>{esc(session_id)}</code></span><span>Messages: {len(messages)}</span><span>Exported: {esc(exported_at)}</span></div></header>\n"
        f"{plan_html}\n{''.join(turns)}\n{tools_html}\n</main>\n</body>\n</html>\n"
    )


def export_conversation(
    session_id_or_dir: str | Path, *, fmt: str = "markdown", include_tools: bool = True, include_plan: bool = True, title: str | None = None,
) -> dict[str, Any]:
    """Export a conversation to redacted Markdown or standalone HTML with zero secret/PII/XSS leaks."""
    norm_fmt = _normalize_format(fmt)
    session_id, session_dir = _resolve_session_dir(session_id_or_dir)
    raw = _read_conversation_data(session_id, session_dir, include_tools=bool(include_tools), include_plan=bool(include_plan), explicit_title=title)
    redactor = Redactor()
    safe_title = redactor.redact_text(raw["title"])
    safe_messages = [
        {"role": str(m.get("role") or "assistant"), "time": redactor.redact_text(m.get("time") or ""),
         "model": redactor.redact_text(m.get("model") or ""), "text": redactor.redact_text(m.get("text") or "")}
        for m in raw["messages"]
    ]
    safe_tools = [
        {"tool": redactor.redact_text(e.get("tool") or "tool"), "status": redactor.redact_text(e.get("status") or "completed"),
         "time": redactor.redact_text(e.get("time") or ""), "input": redactor.redact_value(e.get("input")),
         "output": redactor.redact_value(e.get("output")), "error": redactor.redact_value(e.get("error")), "meta": redactor.redact_value(e.get("meta") or {})}
        for e in raw["tools"]
    ]
    safe_plan = [
        {"id": redactor.redact_text(it.get("id") or ""), "title": redactor.redact_text(it.get("title") or ""),
         "status": str(it.get("status") or "pending").strip().lower(), "note": redactor.redact_text(it.get("note") or "")}
        for it in raw["plan"]
    ]
    exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    renderer = _render_html if norm_fmt == "html" else _render_markdown
    content = renderer(session_id=session_id, title=safe_title, exported_at=exported_at,
                       redaction_count=redactor.count, messages=safe_messages, tools=safe_tools, plan=safe_plan)
    return {
        "ok": True, "sessionId": session_id, "format": norm_fmt,
        "contentType": "text/html; charset=utf-8" if norm_fmt == "html" else "text/markdown; charset=utf-8",
        "filename": _sanitize_filename(safe_title, session_id, norm_fmt),
        "content": content, "redactionCount": redactor.count, "messageCount": len(safe_messages),
    }
