"""HTTP request-body parsing, response receipt recording, v2 workbench proxy, and server reap loop."""

from __future__ import annotations

import json
import time
import urllib.parse


def record_response_receipts(handler, sv, obj, code):
    """先落账，再往 HTTP 连接写字节。连接中断时，客户端仍可用原请求编号查结果。"""
    human_id = getattr(handler, "_human_action_id", None)
    if human_id:
        from loop import human_actions
        try:
            human_actions.finish(human_id, code, obj)
            obj = dict(obj, humanActionId=human_id)
        except Exception:
            obj = dict(
                state="unknown",
                humanActionId=human_id,
                error="操作回执留底未确认，请核对实际产出；系统不会自动重放",
            )
            code = 202
        handler._human_action_id = None
    request_id = getattr(handler, "_operation_id", None)
    if request_id:
        obj = dict(obj, request_id=request_id)
        sv.OPS.finish(
            sv.ROOT,
            request_id,
            code,
            obj,
            "unknown" if code == 202 and obj.get("state") == "unknown" else None,
        )
        handler._operation_id = None
    return obj, code


def read_json_body(handler, sv, path, *, allow_list: bool = False):
    """Read a bounded JSON object (or array when allow_list=True) with socket read timeout."""
    if handler.headers.get("Transfer-Encoding"):
        handler.close_connection = True
        return None, handler._json({"error": "Transfer-Encoding is not supported"}, 400)
    lengths = handler.headers.get_all("Content-Length", [])
    try:
        if len(lengths) > 1:
            raise ValueError("duplicate Content-Length")
        n = int(lengths[0]) if lengths else 0
        if n < 0:
            raise ValueError("negative Content-Length")
    except ValueError:
        handler.close_connection = True
        return None, handler._json({"error": "Invalid Content-Length"}, 400)
    maximum_body = sv.SKILL_ARCHIVE_JSON_LIMIT if path == sv.SKILL_INSTALL_ROUTE else 32 * 1024 * 1024
    if n > maximum_body:
        handler.close_connection = True
        message = "技能压缩包超过 30 MiB" if path == sv.SKILL_INSTALL_ROUTE else "Request body exceeds 32 MiB"
        return None, handler._json({"error": message}, 413)
    previous_timeout = handler.connection.gettimeout()
    try:
        handler.connection.settimeout(15)
        raw = handler.rfile.read(n) if n else b""
        if len(raw) != n:
            raise ValueError("incomplete request body")
        body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        if not isinstance(body, (dict, list) if allow_list else dict):
            raise ValueError("JSON object required")
    except (TimeoutError, OSError):
        handler.close_connection = True
        return None, handler._json({"error": "Request body read timed out"}, 408)
    except (ValueError, UnicodeError):
        handler.close_connection = True
        return None, handler._json({"error": "Invalid JSON request body"}, 400)
    finally:
        handler.connection.settimeout(previous_timeout)
    return body, None


def read_bounded_raw_body(handler, max_bytes: int, too_large_message: str) -> tuple[bytes | None, object]:
    if handler.headers.get("Transfer-Encoding"):
        handler.close_connection = True
        return None, handler._json(
            {
                "ok": False,
                "code": "unsupported_transfer_encoding",
                "errorCode": "unsupported_transfer_encoding",
                "error": "Transfer-Encoding is not supported",
            },
            400,
        )
    lengths = handler.headers.get_all("Content-Length", [])
    try:
        if len(lengths) > 1:
            raise ValueError("duplicate Content-Length")
        n = int(lengths[0]) if lengths else 0
        if n < 0:
            raise ValueError("negative Content-Length")
    except ValueError:
        handler.close_connection = True
        return None, handler._json(
            {
                "ok": False,
                "code": "invalid_content_length",
                "errorCode": "invalid_content_length",
                "error": "Invalid Content-Length",
            },
            400,
        )
    if n > max_bytes:
        handler.close_connection = True
        return None, handler._json(
            {"ok": False, "code": "audio_too_large", "errorCode": "audio_too_large", "error": too_large_message},
            413,
        )
    previous_timeout = handler.connection.gettimeout()
    try:
        handler.connection.settimeout(20)
        raw = handler.rfile.read(n) if n else b""
        if len(raw) != n:
            raise ValueError("incomplete request body")
    except (TimeoutError, OSError):
        handler.close_connection = True
        return None, handler._json(
            {
                "ok": False,
                "code": "request_timeout",
                "errorCode": "request_timeout",
                "error": "Request body read timed out",
            },
            408,
        )
    except ValueError:
        handler.close_connection = True
        return None, handler._json(
            {
                "ok": False,
                "code": "invalid_request",
                "errorCode": "invalid_request",
                "error": "Incomplete request body",
            },
            400,
        )
    finally:
        handler.connection.settimeout(previous_timeout)
    return raw, None


def dispatch_v2_post(handler, sv, path: str, raw_query: str, body):
    from loop import workbench
    q_v2 = (
        urllib.parse.parse_qs(raw_query)
        if (path == "/api/v2/host/mcp-servers" or path.startswith("/api/v2/host/mcp-servers/"))
        else {}
    )
    code, result = workbench.handle("POST", path, q_v2, body, sv)
    result = handler._inject_media_stream_url(code, result)
    if code == 200:
        handler._maybe_revoke_media_stream(path, body)
        handler._emit_post_lifecycle_event(path, body, code, result)
        if isinstance(result, dict) and result.get("serverShuttingDown"):
            handler.close_connection = True
    return handler._json(result, code)


def service_actions(srv, sv) -> None:
    """定期核对本机持有的会话子进程，回收已退出项并处理其待续接状态。"""
    now = time.monotonic()
    if now < getattr(srv, "_next_process_reap", 0):
        return
    srv._next_process_reap = now + 0.5
    sv._DESKTOP_EFFICIENCY.refresh(sv._desktop_work_active)
    try:
        if sv.OE.get_event_bus().has_consumers():
            sv.OE.poll_pending_approvals(sv.P.data_root())
    except Exception:
        pass
    if not sv.PROCS:
        return
    from loop import agent_gateway, conversation_record, workbench

    if not workbench._lock.acquire(blocking=False):
        return
    try:
        for ident, process in list(sv.PROCS.items()):
            if process.poll() is not None:
                run_snap = sv.RT.read(sv.RUNS / ident)
                rc = process.returncode
                run_state = str(run_snap.get("state") or "")
                run_outcome = str(run_snap.get("outcome") or "")
                is_failed = (
                    run_state == "failed"
                    or run_outcome in ("error", "failed")
                    or (rc not in (0, None) and run_state not in ("completed", "interrupted", "waiting_approval"))
                )
                sv._emit_outbound_event(
                    "run.failed" if is_failed else "run.completed",
                    session_id=ident,
                    run_id=run_snap.get("run_id"),
                    payload={
                        "pid": process.pid,
                        "exitCode": rc,
                        "state": run_state or ("failed" if is_failed else "completed"),
                        "outcome": run_outcome or None,
                    },
                )
                agent_gateway.retire(ident, pid=process.pid)
                try:
                    from loop import cli_engines as _ce
                    _ce.revoke_run_mcp_token(conversation_id=ident)
                except Exception:
                    pass
                sv._schedule_atlas_writeback(sv.RUNS / ident, process)
                del sv.PROCS[ident]
                sv._release_owned_proc(ident, process)
                conversation_record.schedule(sv.RUNS / ident)
    finally:
        workbench._lock.release()
