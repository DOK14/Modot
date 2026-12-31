#!/usr/bin/env python3
"""server.py —— 把 harness 包成本地 API，任何前端都能接

安全（三层，别混着算）
    ① 只绑 127.0.0.1 —— 局域网里别人碰不到。
    ② 有鉴权：没有钥匙的请求一律 401（`X-Harness-Token` 或 `Authorization: Bearer`）。
       命令行看钥匙：`python bin/server.py --token`。
    ③ CORS 保留 `*` 不是安全边界，真正的边界是 ②。

用法
    python bin/server.py --port 8788
"""
# 主要引用或加载入口包括 `owned-process.py` 和 `harness_core.py`。
# 这里负责 HTTP 鉴权、路由分发、响应落账、就绪文件原子发布/回滚与主入口；
# 各领域路由与运行时辅助拆在 `loop/server_api/`，工作间业务分派由 `loop/workbench.py` 负责。

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _extract_cli_data_dir(argv: list[str] | None) -> str:
    """Scan CLI args for --data-dir before module-level paths cache data_root()."""
    if not argv:
        return ""
    value = ""
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        if arg == "--data-dir" and idx + 1 < len(argv):
            value = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--data-dir="):
            value = arg.split("=", 1)[1]
        idx += 1
    return value.strip()


if __name__ == "__main__" or (sys.argv and Path(sys.argv[0]).name in ("server.py", "server")):
    _early_data_dir = _extract_cli_data_dir(sys.argv[1:])
    if _early_data_dir:
        os.environ["HARNESS_DATA"] = str(Path(_early_data_dir).expanduser().resolve())

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from loop.observability import get_logger, scrub  # noqa: E402
from loop import paths as P                       # noqa: E402
APP = P.app_root()
ROOT = P.data_root()

from loop import charter as CH                    # noqa: E402
from loop import control as CTRL                  # noqa: E402
from loop import protocol as PROTOCOL             # noqa: E402
from loop import event_index as EI                # noqa: E402
from loop import runtime as RT                    # noqa: E402
from loop import isolate as ISO                   # noqa: E402
from loop import operations as OPS                # noqa: E402
from loop import outbound_events as OE            # noqa: E402
from loop import scoped_auth as SA                # noqa: E402
from loop import win_efficiency                   # noqa: E402
from loop.core_runtime import command as core_command  # noqa: E402
from loop.filelock import atomic_json, FileLock, read_text  # noqa: E402
from loop.legacy_job_archive import LegacyJobArchive  # noqa: E402
from loop.session import fmt_event                # noqa: E402
from loop.server_api import (                     # noqa: E402
    cli_mcp_plugins as _api_cli,
    conversations as _api_conv,
    http_io as _api_http,
    projects_files as _api_proj,
    scheduling_events as _api_sched,
    settings_lifecycle as _api_life,
)


class _SelfModuleProxy:  # Fallback live module view when loaded via spec without sys.modules registration
    pass


_SELF_FALLBACK = _SelfModuleProxy()
_SELF_FALLBACK.__dict__ = globals()


def _self_mod():
    return sys.modules.get(__name__, _SELF_FALLBACK)


INSTANCE_ID = uuid.uuid4().hex
RUNS = ROOT / "runs"
JOBS = RUNS / "jobs"
SKILL_ARCHIVE_LIMIT = 30 * 1024 * 1024
SKILL_ARCHIVE_JSON_LIMIT = 4 * ((SKILL_ARCHIVE_LIMIT + 2) // 3) + 4096
SKILL_INSTALL_ROUTE = "/api/v2/skills/install"
SKILL_REMOVE_ROUTE = "/api/v2/skills/remove"

VOICE_AUDIO_MAX_BYTES = 16 * 1024 * 1024
VOICE_TRANSCRIBE_JSON_LIMIT = 4 * ((VOICE_AUDIO_MAX_BYTES + 2) // 3) + 65536
VOICE_TRANSCRIBE_MULTIPART_LIMIT = VOICE_AUDIO_MAX_BYTES + 262144
VOICE_TRANSCRIBE_ROUTE = "/api/v2/voice/transcribe"
VOICE_STATUS_ROUTE = "/api/v2/voice/status"
VOICE_SETTINGS_ROUTE = "/api/v2/voice/settings"
VOICE_MODEL_ROUTE = "/api/v2/voice/local-model"
VOICE_MODEL_DOWNLOAD_ROUTE = "/api/v2/voice/local-model/download"
VOICE_MODEL_CANCEL_ROUTE = "/api/v2/voice/local-model/cancel"
VOICE_MODEL_DELETE_ROUTE = "/api/v2/voice/local-model/delete"
ONBOARDING_STATUS_ROUTE = "/api/v2/onboarding/status"
ONBOARDING_COMPLETE_ROUTE = "/api/v2/onboarding/complete"

_VOICE_MIME_TO_EXT: dict[str, str] = _api_cli.VOICE_MIME_TO_EXT
ONBOARDING_STARTER_TASKS: tuple[dict[str, str], ...] = _api_life.ONBOARDING_STARTER_TASKS

_WT_LOCK = RUNS / "watchtower.pid"
_WT_ON = False

GFLOW_CFG = ROOT / "harness" / "gitflow.json"
GFLOW_DEFAULT = {
    "codeowners": (
        "# 目录级负责人：谁最懂这块，谁就是这块的默认评审人\n"
        "# 例：app/       @you\n"
        "#     docs/      @colleague\n"
    ),
    "pr_template": (
        "## 这次改了什么\n\n"
        "## 什么时候 rebase 到最新 main 的\n\n"
        "## 跑了什么测试（结果）\n\n"
        "## 有没有冲突，怎么取舍的\n"
    ),
}

POLICY = "workspace"
POLICY_CHOICES = ("readonly", "workspace", "trusted")
POLICY_CN = {"readonly": "只读", "workspace": "工作目录内", "trusted": "信任·底线仍在"}

PROCS: dict[str, subprocess.Popen] = {}
_PROC_OWNERSHIP: dict[str, tuple[subprocess.Popen, str | None, object | None]] = {}
_PROC_OWNERSHIP_LOCK = threading.Lock()
_ATTACH_PROC_FAMILY = False
_DESKTOP_EFFICIENCY = win_efficiency.DesktopEfficiency()
_ATLAS_WRITEBACK_JOBS: set[tuple[str, int]] = set()
_ATLAS_WRITEBACK_LOCK = threading.Lock()

TOKEN_PATH = P.token_file()
TOKEN = ""

_QUEUED: set = set()
_QUEUE_LOCK = threading.Lock()
PENDING_NAME = OPS.PENDING_HEAD
PENDING_CLAIMED = "pending-after.claimed.json"
PENDING_RESULT = "pending-after.result.json"
_PENDING_SUBTASK_DEFERS: dict[str, int] = {}
_PENDING_SUBTASK_MAX_DEFERS = 6
_PENDING_SUBTASK_DEFER_DELAY = 2.0

_ACTIVE_SERVER: WorkbenchHTTPServer | None = None
_ACTIVE_SERVER_LOCK = threading.Lock()
_SHUTDOWN_REQUESTED_SERVER: object | None = None
_SERVER_SERVE_STATE = "stopped"  # "starting" | "serving" | "stopped"
_SERVER_RUN_COUNT = 0

# Direct re-exports for stateless helpers (still monkeypatchable on sv)
_ParentProcessMonitor = _api_life._ParentProcessMonitor
_sanitize_voice_language = _api_cli.sanitize_voice_language
_voice_stt_timeout = _api_cli.voice_stt_timeout
_build_stt_multipart = _api_cli.build_stt_multipart
_normalize_onboarding_engine = _api_life.normalize_onboarding_engine
_read_json = _api_proj.read_json
_peer_disconnected = _api_sched.peer_disconnected
_is_sess_dir = _api_conv.is_sess_dir
_legacy_events = _api_conv.legacy_events
_tail_status = _api_conv.tail_status
_save_images = _api_conv.save_images
_blocking_subtasks = _api_sched.blocking_subtasks
_write_interrupt = _api_conv.write_interrupt
_port_busy = _api_life.port_busy
_win32_pid_exists = _api_life.win32_pid_exists
_reload_host_mcp_from_config = _api_cli.reload_host_mcp_from_config
_start_cli_quota_prewarm = _api_cli.start_cli_quota_prewarm


# ── Live-sv delegating wrappers (preserve every symbol & live monkeypatch target) ──

def _voice_mime_to_ext(raw_mime: str) -> tuple[str, str]:
    return _api_cli.voice_mime_to_ext(_self_mod(), raw_mime)
def _redact_secret_text(text: str, *secrets_arg: str) -> str:
    return _api_cli.redact_secret_text(_self_mod(), text, *secrets_arg)
def _read_voice_stt_file() -> dict:
    return _api_cli.read_voice_stt_file(_self_mod())
def _resolve_voice_stt_provider() -> dict | None:
    return _api_cli.resolve_voice_stt_provider(_self_mod())
def _resolve_local_stt_cmd() -> list[str]:
    return _api_cli.resolve_local_stt_cmd(_self_mod())
def _transcribe_via_openai_compat(audio_bytes: bytes, *, mime_type: str, ext: str, language: str, cfg: dict) -> tuple[int, dict, bool]:
    return _api_cli.transcribe_via_openai_compat(_self_mod(), audio_bytes, mime_type=mime_type, ext=ext, language=language, cfg=cfg)
def _transcribe_via_local_cmd(audio_bytes: bytes, *, ext: str, language: str, cmd_argv: list[str]) -> tuple[int, dict]:
    return _api_cli.transcribe_via_local_cmd(_self_mod(), audio_bytes, ext=ext, language=language, cmd_argv=cmd_argv)
def _voice_transcribe_bytes(
    audio_bytes: bytes, *, mime_type: str, language: str, prompt: str = "", mode_override: str = ""
) -> tuple[int, dict]:
    return _api_cli.voice_transcribe_bytes(
        _self_mod(),
        audio_bytes,
        mime_type=mime_type,
        language=language,
        prompt=prompt,
        mode_override=mode_override,
    )

def _onboarding_file() -> Path:
    return _api_life.onboarding_file(_self_mod())
def _read_onboarding_record() -> dict:
    return _api_life.read_onboarding_record(_self_mod())
def _build_onboarding_status(*, refresh: bool = False) -> dict:
    return _api_life.build_onboarding_status(_self_mod(), refresh=refresh)
def _save_onboarding_complete(body: dict) -> tuple[int, dict]:
    return _api_life.save_onboarding_complete(_self_mod(), body)

def _job_archive():
    return _api_proj.job_archive(_self_mod())
def _jobs_index(*, workspace=None):
    return _api_proj.jobs_index(_self_mod(), workspace=workspace)
def _job_round_events(jid, n, after=0, offset=0, limit=0):
    return _api_proj.job_round_events(_self_mod(), jid, n, after, offset, limit)
def _job_history_response(path, query):
    return _api_proj.job_history_response(_self_mod(), path, query)
def _gflow_config() -> dict:
    return _api_proj.gflow_config(_self_mod())
def _gflow_config_save(body: dict) -> tuple[int, dict]:
    return _api_proj.gflow_config_save(_self_mod(), body)
def _schedule_atlas_writeback(directory, process):
    return _api_proj.schedule_atlas_writeback(_self_mod(), directory, process)

def _watchtower_start(every: int = 10) -> bool:
    return _api_life.watchtower_start(_self_mod(), every=every)
def _track_owned_proc(sid: str, proc: subprocess.Popen) -> None:
    return _api_life.track_owned_proc(_self_mod(), sid, proc)
def _release_owned_proc(sid: str, proc: subprocess.Popen | None = None) -> None:
    return _api_life.release_owned_proc(_self_mod(), sid, proc)
def _policy_file():
    return _api_life.policy_file(_self_mod())
def _load_policy() -> str:
    return _api_life.load_policy(_self_mod())
def _save_policy(v: str) -> str:
    return _api_life.save_policy(_self_mod(), v)
def _state() -> dict:
    return _api_life.state(_self_mod())

def _emit_outbound_event(event_type: str, *, session_id=None, run_id=None, payload=None) -> None:
    return _api_sched.emit_outbound_event(_self_mod(), event_type, session_id=session_id, run_id=run_id, payload=payload)
def _queue_after(d, proc, fn, limit: float | None = 1800):
    return _api_sched.queue_after(_self_mod(), d, proc, fn, limit=limit)
def _save_pending(d: Path, kind: str, request: dict, *, append=False) -> bool:
    return _api_sched.save_pending(_self_mod(), d, kind, request, append=append)
def _claim_pending(d: Path) -> dict | None:
    return _api_sched.claim_pending(_self_mod(), d)
def _publish_pending(rec, result):
    return _api_sched.publish_pending(_self_mod(), rec, result)
def _wait_subtasks_settled(d: Path, *, cancel_ordinary: bool = False, timeout: float = 10.0) -> None:
    return _api_sched.wait_subtasks_settled(_self_mod(), d, cancel_ordinary=cancel_ordinary, timeout=timeout)
def _run_pending(d: Path) -> None:
    return _api_sched.run_pending(_self_mod(), d)
def _dispatch_pending(d, rec):
    return _api_sched.dispatch_pending(_self_mod(), d, rec)
def _acknowledge_pending(d: Path, *, wait_for_launch=True) -> tuple[int, dict]:
    return _api_sched.acknowledge_pending(_self_mod(), d, wait_for_launch=wait_for_launch)
def _queue_pending(d: Path, proc, kind: str, request: dict) -> bool:
    return _api_sched.queue_pending(_self_mod(), d, proc, kind, request)
def _recover_one(d: Path, *, delay: float = 0.0) -> bool:
    return _api_sched.recover_one(_self_mod(), d, delay=delay)
def _recover_pending() -> None:
    return _api_sched.recover_pending(_self_mod())

def _is_visible(d: Path) -> bool:
    return _api_conv.is_visible(_self_mod(), d)
def _resolve_sid(sid: str) -> Path | None:
    return _api_conv.resolve_sid(_self_mod(), sid)
def _events(d: Path, after: int, limit: int = 0) -> list[dict]:
    return _api_conv.events(_self_mod(), d, after, limit)
def _sessions(limit: int) -> list[dict]:
    return _api_conv.sessions(_self_mod(), limit)
def _active_proc(d):
    return _api_conv.active_proc(_self_mod(), d)
def _active_run_count() -> int:
    return _api_conv.active_run_count(_self_mod())
def _desktop_work_active() -> bool:
    return _api_conv.desktop_work_active(_self_mod())
def _spawn_conversation(d, args, policy, launch_intent, *, stdin=None):
    return _api_conv.spawn_conversation(_self_mod(), d, args, policy, launch_intent, stdin=stdin)


def _start(task: str, min_reads=None, min_chars=None, max_turns=None,
           policy: str = "workspace", cwd: str = "", blank: bool = False,
           ctx=None, crew: str = "l0", *, reserved_sid=None) -> tuple[int, dict]:
    return _api_conv.start(
        _self_mod(), task, min_reads, min_chars, max_turns, policy, cwd, blank, ctx, crew,
        reserved_sid=reserved_sid,
    )


def _start_unlocked(task: str, min_reads=None, min_chars=None, max_turns=None,
                    policy: str = "workspace", cwd: str = "", blank: bool = False,
                    ctx=None, crew: str = "l0", *, reserved_sid=None) -> tuple[int, dict]:
    return _api_conv.start_unlocked(
        _self_mod(), task, min_reads, min_chars, max_turns, policy, cwd, blank, ctx, crew,
        reserved_sid=reserved_sid,
    )


def _continue(d: Path, text: str, min_reads=None, min_chars=None,
              max_turns=None, images=None, ctx=None, crew: str = "l0", policy=None, execution_config=None, *,
              user_input=True, steering=False, worker_wake=None, scheduled_start=False, wait_for_launch=True,
              from_pending=False, attachment_ids=None, github_context=None, handoff_id=None, restart_run=None,
              allow_paused=False, relayed_from=None):
    return _api_conv.continue_turn(
        _self_mod(), d, text, min_reads, min_chars, max_turns, images, ctx, crew, policy, execution_config,
        user_input=user_input, steering=steering, worker_wake=worker_wake, scheduled_start=scheduled_start,
        wait_for_launch=wait_for_launch, from_pending=from_pending, attachment_ids=attachment_ids,
        github_context=github_context, handoff_id=handoff_id, restart_run=restart_run,
        allow_paused=allow_paused, relayed_from=relayed_from,
    )


def _continue_unlocked(d: Path, text: str, min_reads=None, min_chars=None,
                       max_turns=None, images=None, ctx=None, crew: str = "l0", policy=None, execution_config=None, *,
                       launch_intent=None, fresh_native=False) -> tuple[int, dict]:
    return _api_conv.continue_unlocked(
        _self_mod(), d, text, min_reads, min_chars, max_turns, images, ctx, crew, policy, execution_config,
        launch_intent=launch_intent, fresh_native=fresh_native,
    )


def _install_shutdown_signals(srv):
    return _api_life.install_shutdown_signals(_self_mod(), srv)
def _set_active_server(srv: WorkbenchHTTPServer | None) -> None:
    return _api_life.set_active_server(_self_mod(), srv)
def _mark_shutting_down(srv: WorkbenchHTTPServer | None = None) -> bool:
    return _api_life.mark_shutting_down(_self_mod(), srv)
def _mark_owned_cleanup_done(srv: WorkbenchHTTPServer | None = None) -> None:
    return _api_life.mark_owned_cleanup_done(_self_mod(), srv)
def _is_shutting_down(srv: object | None = None) -> bool:
    return _api_life.is_shutting_down(_self_mod(), srv)
def _enter_serve_loop(srv: WorkbenchHTTPServer) -> bool:
    return _api_life.enter_serve_loop(_self_mod(), srv)
def _leave_serve_loop(srv: WorkbenchHTTPServer) -> None:
    return _api_life.leave_serve_loop(_self_mod(), srv)
def _request_shutdown(delay: float = 0.05) -> bool:
    return _api_life.request_shutdown(_self_mod(), delay=delay)
def _bind_data_dir(data_dir: str | Path) -> Path:
    return _api_life.bind_data_dir(_self_mod(), data_dir)
def _stop_owned_procs(*, grace_seconds: float = 1.5) -> None:
    return _api_life.stop_owned_procs(_self_mod(), grace_seconds=grace_seconds)
def _shutdown_server_resources(sv, srv: WorkbenchHTTPServer | None, *, drain_timeout: float = 8.0) -> None:
    return _api_life.shutdown_server_resources(sv, srv, drain_timeout=drain_timeout)


def _start_parent_watchdog(
    parent_pid: int,
    on_parent_exit,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float = 0.25,
    monitor: _ParentProcessMonitor | None = None,
    identity_fn=None,
) -> threading.Thread | None:
    return _api_life.start_parent_watchdog(
        _self_mod(), parent_pid, on_parent_exit,
        stop_event=stop_event, poll_interval=poll_interval, monitor=monitor, identity_fn=identity_fn,
    )


# ── Core HTTP Server & Auth Token ──

class WorkbenchHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64

    def service_actions(self):
        return _api_http.service_actions(self, _self_mod())


def load_token(mint: bool = True) -> tuple[str, str]:
    """定这把钥匙：(token, 来源)。来源写进启动日志，别让人猜到底认哪一把。"""
    env = (os.environ.get("HARNESS_TOKEN") or os.environ.get("HARNESS_AUTH_TOKEN") or "").strip()
    if env:
        return env, "环境变量 HARNESS_TOKEN"
    try:
        if TOKEN_PATH.exists():
            t = TOKEN_PATH.read_text(encoding="utf-8", errors="replace").strip()
            if t:
                return t, str(TOKEN_PATH)
    except OSError:
        pass
    if not mint:
        return "", ""
    t = secrets.token_urlsafe(24)
    try:
        TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_PATH.write_text(t + "\n", encoding="utf-8")
    except OSError as e:
        get_logger(__name__).error("✗ 钥匙写不进去（%s）：%s" % (TOKEN_PATH, e))
        raise
    return t, str(TOKEN_PATH)


# ── HTTP Request Handler (Auth, Scopes, Receipts, Route Dispatch Table) ──

class H(BaseHTTPRequestHandler):
    server_version = "harness/0.1"

    _EPHEMERAL_VIDEO_TICKET_RE = re.compile(
        r"^/api/v2/(?:workroom/linked-file/video-ticket"
        r"|conversations/threads/[^/]+/artifacts/[^/]+/versions/[^/]+/video-ticket)$"
    )

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Harness-Token, Authorization, X-Request-ID, X-Harness-Client-Version, Range, Last-Event-ID",
        )
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, PUT, DELETE, OPTIONS")

    def _key(self) -> str:
        t = (self.headers.get("X-Harness-Token") or "").strip()
        if t:
            return t
        a = (self.headers.get("Authorization") or "").strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip()
        return ""

    def _authed(self) -> bool:
        self._principal = None
        req_path = urllib.parse.urlparse(self.path).path.rstrip("/")
        internal = SA.authorize_internal_route(self, req_path, _self_mod())
        if internal is not None:
            return internal
        got, want = self._key(), TOKEN
        if not want or not got:
            return False
        if hmac.compare_digest(got, want):
            self._principal = SA.root_principal()
            return True
        self._principal = SA.authenticate_token(got, want, data_root=P.data_root())
        return self._principal is not None

    def _check_scope(self, path: str, q=None, body=None) -> bool:
        denied = SA.authorize_request(
            getattr(self, "_principal", None), self.command, path, query=q, body=body, data_root=P.data_root()
        )
        if denied is not None:
            self._json(denied[1], denied[0])
            return False
        return True

    def _deny(self):
        return self._json({
            "error": "这个接口要钥匙。界面从应用里打开就有；"
                     "命令行用 `python bin/server.py --token` 看这把钥匙，"
                     "然后带 header `X-Harness-Token`。",
            "auth": True,
        }, 401)

    def _record_response_receipts(self, obj, code):
        return _api_http.record_response_receipts(self, _self_mod(), obj, code)

    def _json(self, obj, code: int = 200):
        obj, code = self._record_response_receipts(obj, code)
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _send_raw(self, code: int, headers: dict[str, str], raw: bytes):
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        if not any(k.lower() == "content-length" for k in headers):
            self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass

    def _read_post_body(self, path):
        return self._read_json_body(path, allow_list=False)

    def _read_json_body(self, path, *, allow_list: bool = False):
        return _api_http.read_json_body(self, _self_mod(), path, allow_list=allow_list)

    def _read_bounded_raw_body(self, max_bytes: int, too_large_message: str) -> tuple[bytes | None, object]:
        return _api_http.read_bounded_raw_body(self, max_bytes, too_large_message)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_DELETE(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/")
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, q):
            return
        if _is_shutting_down(getattr(self, "server", None)):
            self.close_connection = True
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新请求"}, 503)
        if SA.dispatch_delete(self, path, q, P.data_root()):
            return
        if path == VOICE_MODEL_ROUTE:
            return self._delete_voice_local_model()
        if path == "/api/v2/events/callbacks" or path.startswith("/api/v2/events/callbacks/"):
            return self._delete_event_callback(path, q)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            return self._delete_host_context(hc_match.group(1))
        if path == "/api/v2/host/mcp-servers" or path.startswith("/api/v2/host/mcp-servers/"):
            from loop import workbench
            code, result = workbench.handle("DELETE", path, q, {}, _self_mod())
            return self._json(result, code)
        iso_del = re.fullmatch(r"/api/v2/desktop/isolated/sessions/([^/]+)", path)
        if iso_del:
            from loop.desktop_cu import routes as desktop_routes
            code, result = desktop_routes.route(
                "DELETE",
                ["isolated", "sessions", urllib.parse.unquote(iso_del.group(1))],
                q,
                {},
                server=_self_mod(),
            )
            return self._json(result, code)
        if path.startswith("/api/"):
            return self._json({"error": "不支持该路径的 DELETE 请求"}, 405)
        return self._json({"error": "没有这个接口"}, 404)

    def do_PUT(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        path = u.path.rstrip("/")
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, urllib.parse.parse_qs(u.query)):
            return
        if _is_shutting_down(getattr(self, "server", None)):
            self.close_connection = True
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新请求"}, 503)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            body, error_response = self._read_json_body(path, allow_list=True)
            if body is None:
                return error_response
            return self._put_host_context(hc_match.group(1), body)
        if path.startswith("/api/"):
            return self._json({"error": "不支持该路径的 PUT 请求"}, 405)
        return self._json({"error": "没有这个接口"}, 404)

    def do_HEAD(self):
        u = urllib.parse.urlparse(self.path)
        from loop import media_stream
        ticket = media_stream.match_stream_ticket(u.path)
        if ticket is not None:
            return media_stream.serve_stream(self, ticket, head_only=True)
        if not self._authed():
            code = 401
        else:
            denied = SA.authorize_request(
                getattr(self, "_principal", None),
                "HEAD",
                u.path.rstrip("/"),
                query=urllib.parse.parse_qs(u.query),
                data_root=P.data_root(),
            )
            code = denied[0] if denied is not None else 404
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        from loop import media_stream
        stream_ticket = media_stream.match_stream_ticket(u.path)
        if stream_ticket is not None:
            return media_stream.serve_stream(self, stream_ticket, head_only=False)
        path = u.path.rstrip("/")

        if not (path == "/api/health" and "full" not in q):
            if not self._authed():
                return self._deny()
            if not self._check_scope(path, q):
                return

        if SA.dispatch_get(self, path, q, P.data_root(), _self_mod()):
            return
        iso_frame_match = re.fullmatch(r"/api/v2/desktop/isolated/sessions/([^/]+)/frame", path)
        if iso_frame_match:
            from loop.desktop_cu import routes as desktop_routes
            sid_raw = urllib.parse.unquote(iso_frame_match.group(1))
            fmt = str((q.get("format") or [""])[0] or "").strip().lower()
            code, hdrs, raw = desktop_routes.read_isolated_frame_http(sid_raw, as_json=(fmt == "json"))
            return self._send_raw(code, hdrs, raw)
        if path == "/api/v2/events/stream":
            return self._get_outbound_event_stream(q)
        if path == "/api/v2/events/callbacks":
            return self._get_event_callbacks()
        if path.startswith("/api/v2/events/callbacks/"):
            return self._get_event_callback_one(path)
        if path == ONBOARDING_STATUS_ROUTE:
            return self._get_onboarding_status(q)
        if path == VOICE_STATUS_ROUTE:
            return self._get_voice_status(q)
        hc_match = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/host-context", path)
        if hc_match:
            return self._get_host_context(hc_match.group(1))

        managed_skills = path == "/api/v2/skills" or path.startswith("/api/v2/skills/")
        managed_tools = path == "/api/v2/external-tools" or path.startswith("/api/v2/external-tools/")
        if managed_skills:
            path = "/api/skills" + path[len("/api/v2/skills"):]
        elif managed_tools:
            path = "/api/mcp" + path[len("/api/v2/external-tools"):]

        if path.startswith("/api/v2/"):
            from loop import workbench
            code, result = workbench.handle("GET", path, q, {}, _self_mod())
            return self._json(result, code)

        if path.startswith("/api/operations/"):
            return self._get_operation_receipt(path)
        if path == "/api/jobs" or path.startswith("/api/jobs/"):
            response = _job_history_response(path, q)
            if response is not None:
                code, result = response
                return self._json(result, code)
        if path == "/api/gflow/config":
            return self._json(_gflow_config())
        if path == "/api/models":
            return self._get_model_profiles()
        if path == "/api/context":
            return self._get_context_snapshot(q)
        if path == "/api/skills" or path.startswith("/api/skills/"):
            return self._get_skill_catalog(path, q, managed_skills)
        if path == "/api/sessions" or path.startswith("/api/sessions/"):
            return self._get_session_history(path, q)
        if path == "/api/commands" or path.startswith("/api/commands/"):
            return self._get_slash_command(path)
        if path == "/api/mcp" or (path.startswith("/api/mcp/") and path.endswith("/probe")):
            return self._get_external_tools(path, managed_tools)
        if path == "/api/health":
            return self._get_health(q)
        if path == "/api/state":
            return self._json(_state())
        if path == "/api/probe":
            return self._get_judge_probe(q)
        if path == "/api/memory":
            return self._get_legacy_memory()
        if path == "/api/grants":
            return self._get_grants()
        if path == "/api/facts":
            return self._get_legacy_facts(u.query)
        if path == "/api/habits":
            return self._get_legacy_habits()
        if path == "/api/config":
            return self._get_global_config()
        return self._json({"error": "没有这个接口"}, 404)

    def do_POST(self):
        self._operation_id = None
        self._human_action_id = None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path.rstrip("/")
        if not self._authed():
            self.close_connection = True
            return self._deny()
        if not self._check_scope(path, q):
            self.close_connection = True
            return
        if path == VOICE_TRANSCRIBE_ROUTE:
            if _is_shutting_down(getattr(self, "server", None)):
                self.close_connection = True
                return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新任务"}, 503)
            return self._post_voice_transcribe(q)
        body, error_response = self._read_post_body(path)
        if body is None:
            return error_response

        if not self._authed():
            return self._deny()
        if not self._check_scope(path, q, body):
            return

        if _is_shutting_down(getattr(self, "server", None)) and path not in (
            "/api/v2/lifecycle",
            "/api/operations/reconcile",
            "/api/v2/cli-engines/warm-stop",
            "/api/v2/cli-engines/warm-status",
            "/api/v2/desktop/efficiency",
        ):
            self.close_connection = True
            if path == "/api/v2/cli-engines/warm-turn":
                return self._json(
                    {"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新派发", "submitted": False, "safeFallback": False},
                    503,
                )
            return self._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新任务"}, 503)

        if SA.dispatch_post(self, path, q, body, P.data_root(), _self_mod()):
            return
        if path == "/api/v2/desktop/efficiency":
            return _api_life.post_desktop_efficiency(self, _self_mod(), body)
        if path == "/api/v2/events/callbacks":
            return self._post_event_callback(body)
        if path in (ONBOARDING_COMPLETE_ROUTE, ONBOARDING_STATUS_ROUTE):
            return self._post_onboarding_complete(body)
        if path == VOICE_SETTINGS_ROUTE:
            return self._post_voice_settings(body)
        if path == VOICE_MODEL_DOWNLOAD_ROUTE:
            return self._post_voice_local_model_download(body)
        if path == VOICE_MODEL_CANCEL_ROUTE:
            return self._post_voice_local_model_cancel(body)
        if path == VOICE_MODEL_DELETE_ROUTE:
            return self._delete_voice_local_model()

        legacy_stop = path.startswith("/api/sessions/") and path.endswith("/stop")
        if legacy_stop:
            try:
                PROTOCOL.validate_command(body)
            except ValueError as e:
                return self._json({"error": str(e)}, 400)
        from loop import legacy_migration as _MIG, workbench as _WB
        from loop.human_actions import safe_stop
        if not safe_stop(path, body):
            try:
                _MIG.check_client(path, self.headers.get("X-Harness-Client-Version"))
            except _WB.Problem as error:
                return self._json({"ok": False, "code": error.code, "error": error.message}, error.status)
        if path == "/api/jobs" or path.startswith("/api/jobs/"):
            return self._json({"code": "execution_retired", "error": "旧任务仅供查看，请在会话中建立持续委托"}, 410)
        if path == "/api/operations/reconcile":
            return self._post_operation_reconciliation(body)

        request_id = self.headers.get("X-Request-ID")
        if path == "/api/agent-tools":
            from loop import agent_gateway, workbench
            authorized_ident = agent_gateway.authorize(self.headers.get("X-Harness-Agent-Token"), _self_mod())
            try:
                agent_gateway.validate_call(authorized_ident, body, request_id or "")
            except workbench.Problem as error:
                return self._json({"ok": False, "code": error.code, "error": error.message}, error.status)
        if request_id and not self._is_ephemeral_video_ticket_route(path):
            claimed, response = self._claim_request_operation(path, body, request_id)
            if not claimed:
                return response

        if path == "/api/sessions" or re.fullmatch(
            r"/api/sessions/[^/]+/(say|interrupt|pin|rename|delete)", path
        ):
            return self._json({
                "code": "legacy_session_write_retired",
                "error": "旧会话写入口已停用，请使用 /api/v2/conversations/threads。旧记录可继续查看。",
            }, 410)

        if path == "/api/agent-tools":
            return self._post_agent_tools(body)
        if path == "/api/v2/cli-engines/mcp-call":
            return _api_cli.post_cli_mcp_call(self, _self_mod(), body)
        if path == "/api/v2/cli-engines/warm-turn":
            return _api_cli.post_cli_warm_turn(self, _self_mod(), body)
        if path == "/api/v2/cli-engines/warm-attach":
            return _api_cli.post_cli_warm_attach(self, body)
        if path == "/api/v2/cli-engines/warm-status":
            return _api_cli.post_cli_warm_status(self, body)
        if path == "/api/v2/cli-engines/warm-stop":
            return _api_cli.post_cli_warm_stop(self, body)

        if not path.startswith("/api/v2/"):
            from loop import human_actions
            try:
                self._human_action_id = human_actions.begin(path, body)
            except Exception:
                if not safe_stop(path, body):
                    return self._json({"error": "人工操作留底不可用，尚未开始新操作"}, 503)
        if path.startswith("/api/v2/") and path not in (SKILL_INSTALL_ROUTE, SKILL_REMOVE_ROUTE):
            return _api_http.dispatch_v2_post(self, _self_mod(), path, u.query, body)

        pending_match = re.fullmatch(r"/api/sessions/([A-Za-z0-9._-]+)/pending/resolve", path)
        if pending_match:
            return self._post_legacy_pending_resolution(pending_match.group(1), body)
        if path == "/api/gflow/config":
            code, out = _gflow_config_save(body)
            return self._json(out, code)
        apply_match = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/apply", path)
        if apply_match:
            return self._post_legacy_child_apply(apply_match.group(1), apply_match.group(2))
        if path == "/api/rules/exception/revoke":
            return self._post_rule_exception_revoke(body)
        if path == "/api/habits" or path.startswith("/api/habits/"):
            result = self._post_legacy_habits(path, body)
            if result is not None:
                return self._json(result)
        steer_match = re.fullmatch(r"/api/sessions/([^/]+)/sub/(\d{1,4})/steer", path)
        if steer_match:
            return self._post_legacy_child_steer(steer_match.group(1), steer_match.group(2), body)
        if legacy_stop:
            return self._post_legacy_stop(path, body)
        if path in ("/api/skills/install", SKILL_INSTALL_ROUTE):
            return self._post_skill_install(body)
        if path == "/api/commands/expand":
            return self._post_slash_command_expand(body)
        if path in ("/api/skills/remove", SKILL_REMOVE_ROUTE):
            return self._post_skill_remove(path, body)
        if path == "/api/diagnose":
            return self._post_diagnostics(body)
        if path == "/api/grants":
            return self._post_grant_decision(body)
        if path in ("/api/facts/drop", "/api/facts/edit", "/api/facts/prune"):
            return self._post_legacy_facts(path, body)
        if path == "/api/memory/revert":
            return self._post_legacy_memory_revert(body)
        if path == "/api/policy":
            return self._post_legacy_policy(body)
        if path == "/api/models":
            return self._post_model_profiles(body)
        return self._json({"error": "没有这个接口"}, 404)

    # ── Delegated handler methods (preserved on H for subclass & direct-call compatibility) ──
    @classmethod
    def _is_ephemeral_video_ticket_route(cls, path: str) -> bool:
        return bool(cls._EPHEMERAL_VIDEO_TICKET_RE.fullmatch(path or ""))
    def _inject_media_stream_url(self, code: int, result):
        return _api_proj.inject_media_stream_url(self, code, result)
    def _maybe_revoke_media_stream(self, path: str, body) -> None:
        return _api_proj.maybe_revoke_media_stream(path, body)
    def _get_health(self, q):
        return _api_life.get_health(self, _self_mod(), q)
    def _get_judge_probe(self, q):
        return _api_life.get_judge_probe(self, _self_mod(), q)
    def _post_diagnostics(self, body):
        return _api_life.post_diagnostics(self, body)
    def _get_context_snapshot(self, q):
        return _api_proj.get_context_snapshot(self, _self_mod(), q)
    def _get_session_history(self, path, q):
        return _api_conv.get_session_history(self, _self_mod(), path, q)
    def _get_skill_catalog(self, path, q, managed_skills):
        return _api_cli.get_skill_catalog(self, _self_mod(), path, q, managed_skills)
    def _get_external_tools(self, path, managed_tools):
        return _api_cli.get_external_tools(self, _self_mod(), path, managed_tools)
    def _get_outbound_event_stream(self, q):
        return _api_sched.get_outbound_event_stream(self, _self_mod(), q)
    def _get_event_callbacks(self):
        return _api_sched.get_event_callbacks(self, _self_mod())
    def _get_event_callback_one(self, path):
        return _api_sched.get_event_callback_one(self, _self_mod(), path)
    def _post_event_callback(self, body):
        return _api_sched.post_event_callback(self, _self_mod(), body)
    def _delete_event_callback(self, path, q):
        return _api_sched.delete_event_callback(self, _self_mod(), path, q)
    def _get_host_context(self, raw_sid):
        return _api_sched.get_host_context(self, _self_mod(), raw_sid)
    def _put_host_context(self, raw_sid, body):
        return _api_sched.put_host_context(self, _self_mod(), raw_sid, body)
    def _delete_host_context(self, raw_sid):
        return _api_sched.delete_host_context(self, _self_mod(), raw_sid)
    def _post_voice_transcribe(self, q):
        return _api_cli.post_voice_transcribe(self, _self_mod(), q)
    def _get_voice_status(self, q):
        return _api_cli.get_voice_status(self, _self_mod(), q)
    def _post_voice_settings(self, body):
        return _api_cli.post_voice_settings(self, _self_mod(), body)
    def _post_voice_local_model_download(self, body):
        return _api_cli.post_voice_local_model_download(self, _self_mod(), body)
    def _post_voice_local_model_cancel(self, body):
        return _api_cli.post_voice_local_model_cancel(self, _self_mod(), body)
    def _delete_voice_local_model(self):
        return _api_cli.delete_voice_local_model(self, _self_mod())
    def _get_onboarding_status(self, q):
        return _api_life.get_onboarding_status(self, _self_mod(), q)
    def _post_onboarding_complete(self, body):
        return _api_life.post_onboarding_complete(self, _self_mod(), body)
    def _emit_post_lifecycle_event(self, path, body, code, result):
        return _api_sched.emit_post_lifecycle_event(_self_mod(), path, body, code, result)
    def _get_operation_receipt(self, path):
        return _api_sched.get_operation_receipt(self, _self_mod(), path)
    def _post_operation_reconciliation(self, body):
        return _api_sched.post_operation_reconciliation(self, _self_mod(), body)
    def _claim_request_operation(self, path, body, request_id):
        return _api_sched.claim_request_operation(self, _self_mod(), path, body, request_id)
    def _post_agent_tools(self, body):
        return _api_cli.post_agent_tools(self, _self_mod(), body)
    def _post_skill_install(self, body):
        return _api_cli.post_skill_install(self, _self_mod(), body)
    def _post_skill_remove(self, path, body):
        return _api_cli.post_skill_remove(self, _self_mod(), path, body)
    def _get_slash_command(self, path):
        return _api_cli.get_slash_command(self, _self_mod(), path)
    def _post_slash_command_expand(self, body):
        return _api_cli.post_slash_command_expand(self, _self_mod(), body)
    def _get_model_profiles(self):
        return _api_life.get_model_profiles(self)
    def _post_model_profiles(self, body):
        return _api_life.post_model_profiles(self, body)
    def _get_global_config(self):
        return _api_life.get_global_config(self)
    def _post_legacy_policy(self, body):
        return _api_life.post_legacy_policy(self, _self_mod(), body)
    def _get_legacy_memory(self):
        return _api_proj.get_legacy_memory(self, _self_mod())
    def _get_legacy_facts(self, query):
        return _api_proj.get_legacy_facts(self, _self_mod(), query)
    def _get_legacy_habits(self):
        return _api_proj.get_legacy_habits(self)
    def _post_legacy_habits(self, path, body):
        return _api_proj.post_legacy_habits(path, body)
    def _post_legacy_facts(self, path, body):
        return _api_proj.post_legacy_facts(self, _self_mod(), path, body)
    def _post_legacy_memory_revert(self, body):
        return _api_proj.post_legacy_memory_revert(self, _self_mod(), body)
    def _get_grants(self):
        return _api_sched.get_grants(self)
    def _post_grant_decision(self, body):
        return _api_sched.post_grant_decision(self, _self_mod(), body)
    def _post_rule_exception_revoke(self, body):
        return _api_sched.post_rule_exception_revoke(self, body)
    def _post_legacy_pending_resolution(self, session_id, body):
        return _api_conv.post_legacy_pending_resolution(self, _self_mod(), session_id, body)
    def _post_legacy_child_apply(self, session_id, child_id):
        return _api_conv.post_legacy_child_apply(self, _self_mod(), session_id, child_id)
    def _post_legacy_child_steer(self, session_id, child_id, body):
        return _api_conv.post_legacy_child_steer(self, _self_mod(), session_id, child_id, body)
    def _post_legacy_stop(self, path, body):
        return _api_conv.post_legacy_stop(self, _self_mod(), path, body)
    def log_message(self, *a):
        return


# ── Ready-File Atomic Publish & Rollback ──

def _ready_file_lock_path(ready_path: Path) -> Path:
    """Return a short-lived cross-process lock file path keyed on the canonical ready-file path."""
    resolved = ready_path.expanduser().resolve()
    canonical = os.path.normcase(str(resolved))
    key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return resolved.parent / f".ready-{key}.lock"


def _retry_win_replace(src: str, dst: str, timeout: float = 1.0, *, before_publish=None) -> bool:
    deadline = time.monotonic() + timeout
    while True:
        if before_publish is not None and not before_publish():
            return False
        try:
            os.replace(src, dst)
            return True
        except PermissionError as error:
            if (
                os.name != "nt"
                or getattr(error, "winerror", None) not in (5, 32, 33)
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.01)


def _retry_win_unlink(target: Path, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            target.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as error:
            if (
                os.name != "nt"
                or getattr(error, "winerror", None) not in (5, 32, 33)
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.01)


def _write_ready_file(
    ready_path: Path,
    payload: dict,
    *,
    before_publish=None,
    enter_service=None,
    lock_timeout: float = 10.0,
) -> Path | None:
    """Atomically write headless server readiness metadata under a short-lived path lock."""
    resolved = ready_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _ready_file_lock_path(resolved)
    with FileLock(lock_path, timeout=lock_timeout):
        if before_publish is not None and not before_publish():
            return None
        previous = None
        if enter_service is not None and resolved.is_file():
            try:
                previous = json.loads(read_text(resolved))
            except (FileNotFoundError, ValueError):
                pass
        fd, tmp_name = tempfile.mkstemp(
            dir=str(resolved.parent),
            prefix=".ready-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            if not _retry_win_replace(tmp_name, str(resolved), before_publish=before_publish):
                return None
            if enter_service is not None:
                committed = False
                try:
                    committed = enter_service()
                finally:
                    if not committed:
                        try:
                            current = json.loads(read_text(resolved))
                        except (OSError, ValueError):
                            current = None
                        if isinstance(current, dict) and current.get("instanceId") == payload["instanceId"]:
                            pid = previous.get("pid") if isinstance(previous, dict) else None
                            dead = isinstance(pid, int) and pid > 0 and RT.identity(pid) is None
                            if isinstance(previous, dict) and previous.get("instanceId") and not dead:
                                atomic_json(resolved, previous)
                            else:
                                _retry_win_unlink(resolved)
                if not committed:
                    return None
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    return resolved


def _cleanup_ready_file(
    ready_path: Path,
    expected_instance_id: str,
    *,
    lock_timeout: float = 10.0,
) -> bool:
    """Remove ready_path under the shared path lock ONLY if its instanceId still matches ours."""
    if not expected_instance_id:
        return False
    try:
        resolved = ready_path.expanduser().resolve()
    except OSError:
        return False
    if not resolved.parent.is_dir():
        return False
    lock_path = _ready_file_lock_path(resolved)
    try:
        with FileLock(lock_path, timeout=lock_timeout, create_parent=False):
            if not os.path.lexists(resolved) or not resolved.is_file():
                return False
            try:
                raw = read_text(resolved)
                data = json.loads(raw)
            except (OSError, ValueError):
                return False
            if not isinstance(data, dict) or data.get("instanceId") != expected_instance_id:
                return False
            _retry_win_unlink(resolved)
            return True
    except (OSError, TimeoutError):
        return False


# ── Main Entrypoint ──

def main(argv=None) -> int:
    global POLICY, SCHEDULED_TASKS, TOKEN, INSTANCE_ID, _SERVER_RUN_COUNT, _ATTACH_PROC_FAMILY
    ap = argparse.ArgumentParser(description="harness 本地 API")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--data-dir", default=None, help="覆盖可写数据目录（等同于设置 HARNESS_DATA）")
    ap.add_argument("--ready-file", default=None, help="绑定监听成功后原子写入就绪元信息 JSON 的路径，退出时清理")
    ap.add_argument("--headless", action="store_true", help="无头嵌入模式：跳过图谱副核心预加载、watchtower 和 CLI 额度预热")
    ap.add_argument("--host-mcp-config", default=None, help="宿主注入 MCP 配置文件路径或 JSON（设置 MODOT_HOST_MCP_CONFIG 并启动加载）")
    ap.add_argument("--parent-pid", type=int, default=0, help="监听宿主父进程 PID，父进程退出后自动优雅关闭服务")
    ap.add_argument(
        "--policy",
        default=None,
        choices=POLICY_CHOICES,
        help="门禁级别（进程级默认）。不给就用上次在界面上选的那一档，再没有就是 workspace。",
    )
    ap.add_argument("--token", action="store_true", help="只打印这把钥匙然后退出（命令行调试用；不启动服务）")
    a = ap.parse_args(argv)

    if a.data_dir:
        _bind_data_dir(a.data_dir)
    if a.headless:
        os.environ.setdefault("MODOT_DISABLE_CLI_PREWARM", "1")

    try:
        TOKEN, _src = load_token(mint=True)
    except OSError:
        get_logger(__name__).error("✗ 没有可用的钥匙，服务不起（不能退回「裸奔」）")
        return 2
    if a.token:
        print(TOKEN)
        return 0
    if a.port < 0 or a.port > 65535:
        get_logger(__name__).error("✗ 无效端口：%d（须在 0~65535 之间）" % a.port)
        return 2
    if a.port != 0 and _port_busy(a.port):
        get_logger(__name__).error("✗ 端口 %d 已经被别的进程占着 —— 先关掉它，或换个 --port。" % a.port)
        return 2

    parent_monitor: _ParentProcessMonitor | None = None
    if a.parent_pid and a.parent_pid > 0:
        parent_monitor = _ParentProcessMonitor(a.parent_pid)
        if not parent_monitor.bind():
            parent_monitor.close()
            get_logger(__name__).error("父进程已退出，取消无头服务启动。")
            return 0

    if _SERVER_RUN_COUNT > 0:
        INSTANCE_ID = uuid.uuid4().hex
    _SERVER_RUN_COUNT += 1
    run_instance_id = INSTANCE_ID

    _prev_attach_family = _ATTACH_PROC_FAMILY
    _ATTACH_PROC_FAMILY = bool(a.headless or (a.parent_pid and a.parent_pid > 0))
    srv: WorkbenchHTTPServer | None = None
    imagine_jobs = None
    _prewarm_stop = threading.Event()
    _watchdog_stop = threading.Event()
    watchdog_thread: threading.Thread | None = None
    ready_file_path: Path | None = None
    try:
        if not a.headless:
            from loop import atlas_sidecar  # noqa: F401

        POLICY = a.policy or _load_policy() or "workspace"
        _sd = P.seed()
        if _sd.get("copied"):
            print("首次启动：把模板拷到数据目录 —— %s" % "；".join(_sd["copied"]))
        if _sd.get("error"):
            print("✗ 数据目录有问题：%s" % _sd["error"])
        if parent_monitor is not None and not parent_monitor.is_alive():
            return 0
        from loop import conversation_recovery
        tickets = conversation_recovery.candidates(RUNS)
        OPS.recover(ROOT)
        try:
            from loop import change_history
            change_history.recover_pending_cli_changes()
        except Exception:
            logging.getLogger(__name__).exception("Pending CLI change recovery failed")
        _recover_pending()
        from loop import check_sessions, project_processes
        check_sessions.recover()
        project_processes.recover()
        if parent_monitor is not None and not parent_monitor.is_alive():
            return 0
        if not a.headless:
            _watchtower_start()
        _reload_host_mcp_from_config(a.host_mcp_config)
        srv = WorkbenchHTTPServer(("127.0.0.1", a.port), H)
        bound_host = str(srv.server_address[0])
        bound_port = int(srv.server_address[1])
        base_url = "http://%s:%d" % (bound_host, bound_port)
        _set_active_server(srv)
        _install_shutdown_signals(srv)
        if parent_monitor is not None:
            if not parent_monitor.is_alive():
                _mark_shutting_down(srv)
                return 0
            watchdog_thread = _start_parent_watchdog(
                a.parent_pid,
                lambda: _request_shutdown(delay=0.0),
                stop_event=_watchdog_stop,
                monitor=parent_monitor,
            )
        if _is_shutting_down(srv) or (parent_monitor is not None and not parent_monitor.is_alive()):
            _mark_shutting_down(srv)
            return 0
        imagine_jobs = _api_life.start_background_services(_self_mod(), srv, base_url, tickets)
        print("harness 接口：%s/api/health" % base_url)
        print("接口钥匙：%s（`python bin/server.py --token` 查看）" % _src)
        print("门禁：%s（%s）" % (POLICY, "工作目录内自由，出界拒绝" if POLICY == "workspace" else POLICY))
        if not a.headless and os.environ.get("MODOT_DISABLE_CLI_PREWARM") != "1":
            _start_cli_quota_prewarm(delay=1.5, stop_event=_prewarm_stop)
        if a.ready_file:
            ready_payload = {
                "pid": os.getpid(),
                "port": bound_port,
                "host": bound_host,
                "baseUrl": base_url,
                "instanceId": run_instance_id,
                "protocol": "v2",
                "headless": bool(a.headless),
                "tokenPath": str(TOKEN_PATH),
            }
            ready_file_path = _write_ready_file(
                Path(a.ready_file),
                ready_payload,
                before_publish=lambda: (
                    not _is_shutting_down(srv)
                    and (parent_monitor is None or parent_monitor.is_alive())
                ),
                enter_service=lambda: (
                    (parent_monitor is None or parent_monitor.is_alive()) and _enter_serve_loop(srv)
                ),
            )
            if ready_file_path is None:
                _mark_shutting_down(srv)
                return 0
        if ready_file_path is not None or _enter_serve_loop(srv):
            try:
                srv.serve_forever()
            finally:
                _leave_serve_loop(srv)
    except KeyboardInterrupt:
        print("\n停了。")
    finally:
        _api_life.finalize_server_shutdown(
            _self_mod(),
            srv=srv,
            imagine_jobs=imagine_jobs,
            watchdog_stop=_watchdog_stop,
            prewarm_stop=_prewarm_stop,
            watchdog_thread=watchdog_thread,
            ready_file_path=ready_file_path,
            run_instance_id=run_instance_id,
            parent_monitor=parent_monitor,
            prev_attach_family=_prev_attach_family,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
