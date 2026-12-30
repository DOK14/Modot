"""Durable follow-up queue, outbound SSE events, webhooks, host-context, operation receipts, and grants."""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import select
import socket
import threading
import time
import urllib.parse
import uuid


def emit_outbound_event(sv, event_type: str, *, session_id=None, run_id=None, payload=None) -> None:
    """Best-effort publication to the outbound event bus; never disrupts primary API paths."""
    try:
        sv.OE.publish(event_type, session_id=session_id, run_id=run_id, payload=payload)
    except Exception:
        pass


def peer_disconnected(sock) -> bool:
    """Non-blocking check for whether an HTTP SSE client has closed its TCP connection."""
    if sock is None:
        return False
    try:
        readable, _, errored = select.select([sock], [], [sock], 0.0)
    except (OSError, ValueError, TypeError):
        return False
    if errored:
        return True
    if not readable:
        return False
    try:
        peek = sock.recv(1, socket.MSG_PEEK)
        return peek == b""
    except (BlockingIOError, TimeoutError):
        return False
    except OSError:
        return True


def queue_after(sv, d, proc, fn, limit: float | None = 1800):
    """这一轮还在跑时排队，而不是拒绝。"""
    with sv._QUEUE_LOCK:
        if d.name in sv._QUEUED:
            return False
        sv._QUEUED.add(d.name)

    def _go():
        try:
            if proc is not None:
                proc.wait() if limit is None else proc.wait(timeout=limit)
        except Exception:
            pass
        with sv._QUEUE_LOCK:
            sv._QUEUED.discard(d.name)
        try:
            fn()
        except Exception as e:
            try:
                with (Path(d) / "run.log").open("a", encoding="utf-8") as _f:
                    _f.write("\n[排队续跑失败] %s: %s\n" % (type(e).__name__, e))
            except OSError:
                pass

    threading.Thread(target=_go, daemon=True, name="queued-run").start()
    return True


def save_pending(sv, d: Path, kind: str, request: dict, *, append=False) -> bool:
    """先把待办原子落盘，再允许停止当前任务。已有待办时不覆盖人的上一句。"""
    p = d / sv.PENDING_NAME
    rec = {
        "version": 1,
        "kind": kind,
        "state": "waiting",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "request": request,
    }
    with sv._QUEUE_LOCK, sv.FileLock(d / "pending.lock"):
        if (d / sv.PENDING_CLAIMED).exists() and not (d / sv.PENDING_RESULT).exists():
            claimed_rec = sv._read_json(d / sv.PENDING_CLAIMED, {}) or {}
            disp = claimed_rec.get("dispatcher") or {}
            live_dispatch = (
                append
                and bool(disp.get("pid"))
                and disp.get("pid") == os.getpid()
                and disp.get("identity") == sv.RT.identity(os.getpid())
            )
            if not live_dispatch:
                return False
        waiting = sv.OPS.waiting_inputs(d)
        if waiting and not append:
            return False
        try:
            if waiting or ((d / sv.PENDING_CLAIMED).exists() and not (d / sv.PENDING_RESULT).exists()):
                tail = d / sv.OPS.PENDING_TAIL
                tail.mkdir(exist_ok=True)
                sequence = (
                    int(waiting[-1].stem) + 1
                    if waiting and waiting[-1].parent == tail else 1
                )
                p = tail / f"{sequence:020d}.json"
            sv.atomic_json(p, rec)
            return True
        except OSError:
            return False


def claim_pending(sv, d: Path) -> dict | None:
    """原子认领：只有改名成功的一方可以执行，重启不会盲目重放 claimed。"""
    with sv.FileLock(d / "pending.lock"):
        waiting = sv.OPS.waiting_inputs(d)
        claimed, result = d / sv.PENDING_CLAIMED, d / sv.PENDING_RESULT
        if not waiting or (claimed.exists() and not result.exists()):
            return None
        src = waiting[0]
        try:
            rec = json.loads(src.read_text(encoding="utf-8"))
            if claimed.exists():
                previous, outcome = sv._read_json(claimed, {}), sv._read_json(result, {})
                if not previous or not outcome:
                    return None
                prev_id = (previous.get("request") or {}).get("_request_id")
                existing_op = sv.OPS.get(sv.ROOT, prev_id) if prev_id else None
                if not existing_op or existing_op.get("state") in ("processing", "queued"):
                    sv._publish_pending(previous, outcome)
                claimed.unlink()
            result.unlink(missing_ok=True)
            rec["claimed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            rec["dispatcher"] = {"pid": os.getpid(), "identity": sv.RT.identity(os.getpid())}
            sv.atomic_json(src, rec)
            os.replace(src, claimed)
            if len(waiting) > 1:
                os.replace(waiting[1], d / sv.PENDING_NAME)
            return rec
        except (OSError, ValueError):
            return None


def publish_pending(sv, rec, result):
    """领取一次已保存的续接请求后启动；结果关联原记录，应由回执核对。"""
    request = rec.get("request") or {}
    if result.get("reconciled"):
        state = "unknown"
    elif (result.get("out") or {}).get("code") == "archived_conversation":
        state = "not_dispatched"
    else:
        state = "completed" if result.get("ok") else "failed"
    response = sv.OPS.followup_receipt(request, result)
    sv.OPS.finish(
        sv.ROOT,
        request.get("_request_id"),
        result.get("code", 409 if state == "unknown" else 500),
        response,
        state,
    )


def blocking_subtasks(d: Path) -> list[dict]:
    from loop import subtasks as _subtasks, workbench as _wb

    if not (_wb.home() / "subtasks" / d.name).is_dir():
        return []
    try:
        rows = _subtasks.listing(d.name)
    except Exception:
        return []
    return [
        r for r in rows
        if r.get("state") in _subtasks.ACTIVE and not _subtasks.task_scoped(r)
    ]


def wait_subtasks_settled(sv, d: Path, *, cancel_ordinary: bool = False, timeout: float = 10.0) -> None:
    """在获取 workbench._lock / launch_admission 之前等待本会话非跨轮活动子任务收尾，避免与 _worker 互锁。"""
    from loop import subtasks as _subtasks, workbench as _wb

    if not (_wb.home() / "subtasks" / d.name).is_dir():
        return
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        blocking = sv._blocking_subtasks(d)
        if not blocking:
            return
        if cancel_ordinary:
            for r in blocking:
                if r.get("state") in {"queued", "preparing", "running", "unknown"} and not r.get("stopRequested"):
                    try:
                        _subtasks.cancel(
                            d.name,
                            r["id"],
                            sv,
                            code="user_interrupt",
                            reason="用户插话打断父任务，停止上轮子任务",
                        )
                    except Exception:
                        pass
        if any(r.get("id") not in _subtasks._workers for r in blocking):
            try:
                _subtasks.settle_interrupted_children(d.name, sv)
            except Exception:
                pass
            blocking = sv._blocking_subtasks(d)
            if not blocking:
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.1, remaining))
    try:
        _subtasks.settle_interrupted_children(d.name, sv)
    except Exception:
        pass


def run_pending(sv, d: Path) -> None:
    from loop import workbench
    waiting_before = sv.OPS.waiting_inputs(d)
    if not waiting_before:
        with sv._QUEUE_LOCK:
            sv._PENDING_SUBTASK_DEFERS.pop(d.name, None)
        return
    waited_before = False
    if sv._active_proc(d) is None:
        head_before = sv._read_json(waiting_before[0], {}) or {}
        head_kind = str(head_before.get("kind") or "")
        if head_kind in ("interrupt", "say"):
            sv._wait_subtasks_settled(d, cancel_ordinary=(head_kind == "interrupt"), timeout=10.0)
            waited_before = True
    for attempt in range(2):
        need_wait_kind = ""
        defer_subtasks = False
        with workbench.launch_admission(d, wait_for_launch=True) as admitted:
            if not admitted:
                sv._recover_one(d)
                return
            waiting_now = sv.OPS.waiting_inputs(d)
            if not waiting_now:
                with sv._QUEUE_LOCK:
                    sv._PENDING_SUBTASK_DEFERS.pop(d.name, None)
                return
            proc = sv._active_proc(d)
            if proc is None:
                head_now = sv._read_json(waiting_now[0], {}) or {}
                head_kind_now = str(head_now.get("kind") or "")
                if head_kind_now in ("interrupt", "say") and sv._blocking_subtasks(d):
                    if attempt == 0 and not waited_before:
                        need_wait_kind = head_kind_now
                    else:
                        with sv._QUEUE_LOCK:
                            defer_count = sv._PENDING_SUBTASK_DEFERS.get(d.name, 0)
                            if defer_count < sv._PENDING_SUBTASK_MAX_DEFERS:
                                sv._PENDING_SUBTASK_DEFERS[d.name] = defer_count + 1
                                defer_subtasks = True
                            else:
                                sv._PENDING_SUBTASK_DEFERS.pop(d.name, None)
                if not need_wait_kind and not defer_subtasks:
                    with sv._QUEUE_LOCK:
                        sv._PENDING_SUBTASK_DEFERS.pop(d.name, None)
                    rec = sv._claim_pending(d)
                    if rec is None:
                        return
                    sv._dispatch_pending(d, rec)
                    if not sv.OPS.waiting_inputs(d):
                        return
                    proc = sv._active_proc(d)
            if not need_wait_kind and not defer_subtasks:
                waiting_next = sv.OPS.waiting_inputs(d)
                if proc is not None and waiting_next:
                    head_rec = sv._read_json(waiting_next[0], {}) or {}
                    if head_rec.get("kind") == "interrupt":
                        head_req = head_rec.get("request") or {}
                        after_turn = bool(head_req.get("after_turn", True))
                        interrupt_model = bool(head_req.get("interrupt_model", False))
                        try:
                            from loop.control import request_stop
                            request_stop(
                                d,
                                why="工作台用户立即插话重审" if interrupt_model else "用户追加了新的插话",
                                after_turn=after_turn,
                                interrupt_model=interrupt_model,
                                target_pid=proc.pid,
                                target_run_id=sv.RT.read(d).get("run_id"),
                            )
                        except Exception:
                            pass
                        if interrupt_model:
                            try:
                                from loop import cli_warm_pool as _cwp_next
                                _cwp_next.abort_conversation_everywhere(d.name)
                            except Exception:
                                pass
                            try:
                                from loop import subtasks as _sub_next
                                if (workbench.home() / "subtasks" / d.name).is_dir():
                                    _sub_next.cancel_all(
                                        d.name,
                                        sv,
                                        code="user_interrupt",
                                        reason="用户立即打断重审",
                                    )
                            except Exception:
                                pass
                sv._queue_after(d, proc, lambda: sv._run_pending(d), limit=None)
                return
        if defer_subtasks:
            sv._recover_one(d, delay=sv._PENDING_SUBTASK_DEFER_DELAY)
            return
        if need_wait_kind:
            sv._wait_subtasks_settled(d, cancel_ordinary=(need_wait_kind == "interrupt"), timeout=10.0)
            waited_before = True


def dispatch_pending(sv, d, rec):
    kind = str(rec.get("kind") or "")
    req = rec.get("request") or {}
    try:
        if rec.get("cancelled"):
            code, out = 409, sv.OPS.ARCHIVED_INPUT
        elif kind == "pause":
            sv._write_interrupt(d, str(req.get("note") or ""))
            code, out = 200, {"ok": True, "paused": True}
        elif kind == "desktop_resume":
            from loop import desktop_tools, execution_policy

            handoff = desktop_tools._load_wait(d, req["operationId"])
            if not handoff or not handoff.get("userResumed"):
                code, out = 409, {"error": "没有对应的交还记录"}
            elif handoff.get("reconciledEvent"):
                code, out = 200, {"operationId": handoff["id"], "alreadyResumed": True}
            else:
                code, out = sv._continue(
                    d,
                    "用户已交还操作，请根据交接回执继续原任务。原目标仍在时先重新观察，若已关闭，由你结合任务决定重新打开或询问用户。",
                    user_input=False,
                    from_pending=True,
                    handoff_id=handoff["id"],
                    execution_config=execution_policy.for_send(d.name, {}),
                )
        elif kind in ("interrupt", "say"):
            text = str(req.get("text") or "")
            if (
                req.get("crew", "l0") != "l0"
                or (req.get("execution_config") or {}).get("crew", "l0") != "l0"
            ):
                code, out = 409, {"error": "旧档位的待办已退役", "code": "execution_retired"}
            else:
                code, out = sv._continue(
                    d,
                    text,
                    req.get("min_reads"),
                    req.get("min_chars"),
                    req.get("max_turns"),
                    images=req.get("images"),
                    ctx=req.get("ctx"),
                    policy=req.get("policy"),
                    execution_config=req.get("execution_config"),
                    user_input=not req.get("internal_grant_resume"),
                    steering=kind == "interrupt",
                    from_pending=True,
                    attachment_ids=req.get("attachment_ids"),
                    github_context=req.get("github_context"),
                    relayed_from=req.get("relayed_from"),
                )
        else:
            code, out = 400, {"error": "不认识的待办类型：%s" % kind}
        result = {
            "ok": code == 200,
            "code": code,
            "out": out,
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    except Exception as e:
        result = {
            "ok": False,
            "error": "%s: %s" % (type(e).__name__, e),
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
    sv.atomic_json(d / sv.PENDING_RESULT, result)
    sv._publish_pending(rec, result)


def acknowledge_pending(sv, d: Path, *, wait_for_launch=True) -> tuple[int, dict]:
    """Release an ambiguous queue slot after explicit human reconciliation."""
    from loop import workbench

    with ExitStack() as locks:
        try:
            locks.enter_context(sv.FileLock(d / "launch.lock", timeout=10 if wait_for_launch else 0))
        except TimeoutError:
            if wait_for_launch:
                raise
            return workbench.launch_busy()
        locks.enter_context(sv.FileLock(d / "pending.lock"))
        if sv._active_proc(d) is not None:
            return 409, {"error": "运行仍存活或无法确认，不能归档待办"}
        claimed = d / sv.PENDING_CLAIMED
        if not claimed.exists() or (d / sv.PENDING_RESULT).exists():
            return 409, {"error": "没有需要归档的未知待办"}
        rec = sv._read_json(claimed, {}) or {}
        owner = rec.get("dispatcher") or {}
        if owner.get("pid"):
            actual = sv.RT.identity(owner["pid"])
            if actual == "unknown" or (actual is not None and actual == owner.get("identity")):
                return 409, {"error": "派发进程仍存活或无法确认，不能归档待办"}
        result = {
            "ok": False,
            "reconciled": True,
            "outcome": "unknown",
            "note": "用户已核对产出并归档待办；没有自动重跑",
            "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        archive = d / ("pending-archive-" + uuid.uuid4().hex + ".json")
        sv.atomic_json(archive, {"claimed": rec, "acknowledgement": result})
        sv.atomic_json(d / sv.PENDING_RESULT, result)
        sv.OPS.finish(sv.ROOT, (rec.get("request") or {}).get("_request_id"), 409, result, "unknown")
        if sv.OPS.waiting_inputs(d):
            sv._recover_one(d)
        return 200, {"ok": True, "reconciled": True, "outcome": "unknown"}


def queue_pending(sv, d: Path, proc, kind: str, request: dict) -> bool:
    """从持久待续接记录安排后续启动，事件流仍可独立读取。"""
    append = kind in ("say", "interrupt", "desktop_resume") and not request.get("internal_grant_resume")
    if not sv._save_pending(d, kind, request, append=append):
        return False
    sv._queue_after(d, proc, lambda: sv._run_pending(d), limit=None)
    return True


def recover_one(sv, d: Path, *, delay: float = 0.0) -> bool:
    """服务重启或子任务延后重排后恢复一个 waiting：按租约等旧进程，而不是拿内存 Popen。"""
    with sv._QUEUE_LOCK:
        if d.name in sv._QUEUED:
            return False
        sv._QUEUED.add(d.name)

    def _go():
        try:
            if delay > 0:
                time.sleep(float(delay))
            while sv._active_proc(d) is not None:
                time.sleep(0.5)
        except Exception:
            pass
        with sv._QUEUE_LOCK:
            sv._QUEUED.discard(d.name)
        sv._run_pending(d)

    threading.Thread(target=_go, daemon=True, name="pending-recover").start()
    return True


def recover_pending(sv) -> None:
    """只恢复 waiting；claimed 是已认领未确认，自动重放可能重复起任务。"""
    try:
        dirs = [d for d in sv.RUNS.iterdir() if d.is_dir() and sv.OPS.waiting_inputs(d)]
    except OSError:
        dirs = []
    for d in sv.RUNS.iterdir() if sv.RUNS.is_dir() else []:
        claimed = d / sv.PENDING_CLAIMED
        if d.is_dir() and claimed.exists():
            try:
                with sv.FileLock(d / "pending.lock"):
                    if not claimed.exists():
                        continue
                    result_path = d / sv.PENDING_RESULT
                    rec = sv._read_json(claimed, {}) or {}
                    ident = (rec.get("request") or {}).get("_request_id")
                    result = sv._read_json(result_path, {}) or {}
                    if not result and rec.get("cancelled"):
                        result = {"ok": False, "code": 409, "out": sv.OPS.ARCHIVED_INPUT}
                        sv.atomic_json(result_path, result)
                    existing_op = sv.OPS.get(sv.ROOT, ident) if ident else None
                    if result:
                        if not existing_op or existing_op.get("state") in ("processing", "queued"):
                            sv._publish_pending(rec, result)
                        claimed.unlink(missing_ok=True)
                        result_path.unlink(missing_ok=True)
                    else:
                        if not existing_op or existing_op.get("state") in ("processing", "queued"):
                            sv.OPS.finish(
                                sv.ROOT,
                                ident,
                                202,
                                {"error": "服务中断时请求已认领，结果未确认；请核对后处理"},
                                "unknown",
                            )
            except OSError:
                pass

    for d in dirs:
        sv._recover_one(d)


def get_outbound_event_stream(handler, sv, q):
    if sv._is_shutting_down(getattr(handler, "server", None)):
        handler.close_connection = True
        return handler._json({"ok": False, "code": "server_shutting_down", "error": "服务正在关闭，未接受新连接"}, 503)
    header_last_id = (handler.headers.get("Last-Event-ID") or "").strip()
    query_last_id = (q.get("lastEventId") or [""])[0].strip()
    raw_last_id = header_last_id if header_last_id else (query_last_id if query_last_id else None)
    session_id = (q.get("sessionId") or [""])[0].strip() or None
    raw_types = q.get("types")
    keepalive_sec = sv.OE.DEFAULT_SSE_KEEPALIVE_SEC
    raw_ka = (q.get("keepalive") or [""])[0].strip()
    if raw_ka:
        try:
            keepalive_sec = max(0.1, min(60.0, float(raw_ka)))
        except ValueError:
            return handler._json({"ok": False, "code": "invalid_keepalive", "error": "keepalive 必须是数字"}, 400)
    try:
        sub = sv.OE.get_event_bus().subscribe(
            last_event_id=raw_last_id,
            session_id=session_id,
            types=raw_types,
        )
    except sv.OE.OutboundEventError as exc:
        return handler._json(
            {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
            exc.status,
        )
    with sub:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")
        handler._cors()
        handler.end_headers()
        handler.close_connection = True
        try:
            handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return None
        next_keepalive = time.monotonic() + keepalive_sec
        try:
            while True:
                if sv._is_shutting_down(getattr(handler, "server", None)):
                    break
                now = time.monotonic()
                wait_slice = min(0.1, max(0.01, next_keepalive - now))
                kind, ev = sub.next(timeout=wait_slice)
                if kind == "event" and ev is not None:
                    handler.wfile.write(sv.OE.format_sse_event(ev))
                    handler.wfile.flush()
                    next_keepalive = time.monotonic() + keepalive_sec
                    continue
                if kind == "closed":
                    break
                if sv._is_shutting_down(getattr(handler, "server", None)):
                    break
                if sv._peer_disconnected(getattr(handler, "connection", None)):
                    break
                try:
                    sv.OE.poll_pending_approvals(sv.P.data_root())
                except Exception:
                    pass
                if time.monotonic() >= next_keepalive:
                    handler.wfile.write(sv.OE.format_sse_keepalive())
                    handler.wfile.flush()
                    next_keepalive = time.monotonic() + keepalive_sec
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
    return None


def get_event_callbacks(handler, sv):
    return handler._json({"ok": True, "callbacks": sv.OE.list_callbacks()}, 200)


def get_event_callback_one(handler, sv, path):
    cid = urllib.parse.unquote(path[len("/api/v2/events/callbacks/"):].strip("/"))
    if not cid or "/" in cid:
        return handler._json({"ok": False, "code": "not_found", "error": "没有这个回调接口"}, 404)
    cb = sv.OE.get_event_bus().get_callback(cid)
    if cb is None:
        return handler._json({"ok": False, "code": "not_found", "error": "未找到该事件回调"}, 404)
    return handler._json({"ok": True, "callback": cb}, 200)


def post_event_callback(handler, sv, body):
    url = body.get("url") if "url" in body else body.get("callbackUrl")
    try:
        cb = sv.OE.register_callback(
            url,
            types=body.get("types"),
            session_id=body.get("sessionId"),
            secret=body.get("secret"),
            callback_id=body.get("id"),
        )
    except sv.OE.OutboundEventError as exc:
        return handler._json(
            {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
            exc.status,
        )
    return handler._json({"ok": True, "callback": cb}, 201)


def delete_event_callback(handler, sv, path, q):
    if path == "/api/v2/events/callbacks":
        cid = (q.get("id") or [""])[0].strip()
    else:
        cid = urllib.parse.unquote(path[len("/api/v2/events/callbacks/"):].strip("/"))
    if not cid or "/" in cid:
        return handler._json(
            {"ok": False, "code": "invalid_callback", "errorCode": "invalid_callback", "error": "缺少有效的回调 ID"},
            400,
        )
    if not sv.OE.delete_callback(cid):
        return handler._json({"ok": False, "code": "not_found", "error": "未找到该事件回调"}, 404)
    return handler._json({"ok": True, "deleted": True, "id": cid}, 200)


def get_host_context(handler, sv, raw_sid):
    sid = urllib.parse.unquote(raw_sid)
    try:
        slot = sv.OE.get_host_context(sid, data_root=sv.P.data_root())
    except sv.OE.OutboundEventError as exc:
        return handler._json(
            {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
            exc.status,
        )
    return handler._json({"ok": True, **slot}, 200)


def put_host_context(handler, sv, raw_sid, body):
    sid = urllib.parse.unquote(raw_sid)
    try:
        slot = sv.OE.set_host_context(sid, body, data_root=sv.P.data_root(), emit_event=True)
    except sv.OE.OutboundEventError as exc:
        return handler._json(
            {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
            exc.status,
        )
    return handler._json({"ok": True, **slot}, 200)


def delete_host_context(handler, sv, raw_sid):
    sid = urllib.parse.unquote(raw_sid)
    try:
        slot = sv.OE.clear_host_context(sid, data_root=sv.P.data_root(), emit_event=True)
    except sv.OE.OutboundEventError as exc:
        return handler._json(
            {"ok": False, "code": exc.code, "errorCode": exc.code, "error": exc.message},
            exc.status,
        )
    return handler._json({"ok": True, **slot}, 200)


def emit_post_lifecycle_event(sv, path, body, code, result):
    if code != 200:
        return
    try:
        perm_m = re.fullmatch(r"/api/v2/permissions/(?:requests/([^/]+)/decide|([^/]+))", path)
        if perm_m and isinstance(body, dict) and body.get("decision"):
            req_id = urllib.parse.unquote(perm_m.group(1) or perm_m.group(2))
            row = {}
            try:
                from loop import permissions as _perm_ev
                with _perm_ev.database() as db:
                    found = db.execute("SELECT data FROM requests WHERE id=?", (req_id,)).fetchone()
                    if found:
                        row = json.loads(found[0])
            except Exception:
                row = {}
            sv.OE.mark_approval_seen(req_id)
            sv._emit_outbound_event(
                "approval.decided",
                session_id=row.get("sessionId"),
                run_id=row.get("runId"),
                payload={
                    "requestId": req_id,
                    "decision": body.get("decision"),
                    "state": row.get("state") or body.get("decision"),
                    "reviewer": row.get("reviewer") or "human",
                },
            )
            return
        art_m = re.fullmatch(r"/api/v2/conversations/threads/([^/]+)/artifacts", path)
        if art_m and isinstance(result, dict) and result.get("id"):
            ver = result.get("version") if isinstance(result.get("version"), dict) else {}
            src = ver.get("source") if isinstance(ver.get("source"), dict) else {}
            sv._emit_outbound_event(
                "artifact.created",
                session_id=urllib.parse.unquote(art_m.group(1)),
                run_id=src.get("runId"),
                payload={
                    "artifactId": result.get("id"),
                    "title": result.get("title"),
                    "versionId": ver.get("id"),
                    "mime": ver.get("mime"),
                    "bytes": ver.get("bytes"),
                },
            )
    except Exception:
        pass


def get_operation_receipt(handler, sv, path):
    ident = path.rsplit("/", 1)[-1]
    operation = sv.OPS.get(sv.ROOT, ident)
    return handler._json({"operation": operation}, 200 if operation else 404)


def post_operation_reconciliation(handler, sv, body):
    ids = body.get("ids")
    seal_missing = body.get("sealMissing", False)
    if (
        not isinstance(ids, list)
        or not 1 <= len(ids) <= 256
        or any(not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", ident) for ident in ids)
        or type(seal_missing) is not bool
    ):
        return handler._json({"error": "Invalid operation reconciliation request"}, 400)
    return handler._json({"states": sv.OPS.reconcile(sv.ROOT, ids, seal_missing)})


def claim_request_operation(handler, sv, path, body, request_id):
    """Claim a new operation or return the receipt already sent."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
        return False, handler._json({"error": "Invalid X-Request-ID"}, 400)
    try:
        fresh, old = sv.OPS.claim(sv.ROOT, request_id, path, body)
    except ValueError as e:
        return False, handler._json({"error": str(e)}, 409)
    if not fresh:
        if old["response"] is not None:
            return False, handler._json(old["response"], old["code"])
        return False, handler._json(
            {"request_id": request_id, "state": old["state"], "error": "原请求结果待确认，请查询操作状态，不要重复执行"},
            202,
        )
    handler._operation_id = request_id
    body["_request_id"] = request_id
    return True, None


def get_grants(handler):
    from loop import grants as _Gg
    from loop import ruleedit as _REg
    from loop import sandbox_rules as _Sg
    d = _Gg.listing()
    d["rules"] = _Sg.explain()
    try:
        d["exceptions"] = _REg.listing()
    except Exception as _eE:
        d["exceptions"] = {"count": 0, "items": [], "error": str(_eE)}
    try:
        from loop import baseline as _BLg
        d["baseline_hits"] = _BLg.stats(7)
    except Exception as _eB:
        d["baseline_hits"] = {"error": str(_eB)}
    return handler._json(d)


def post_grant_decision(handler, sv, body):
    from loop import grants as _Gg
    act = str(body.get("act") or "allow").strip().lower()
    sig = str(body.get("sig") or "").strip()
    why = str(body.get("why") or "").strip() or "界面里点的"
    label = str(body.get("label") or "").strip()
    if act == "revoke":
        r = _Gg.revoke(sig, why=why, src="ui")
    elif act == "deny":
        r = _Gg.deny(sig, why=why, src="ui", label=label)
    elif act == "never":
        r = _Gg.grant(
            sig,
            kind=str(body.get("kind") or ""),
            mode=_Gg.ONCE,
            ttl=int(body.get("ttl") or _Gg.DEFAULT_TTL),
            why=why + "（并且要求：以后这类都别问）",
            src="ui",
            label=label,
        )
        if r.get("ok"):
            _sc = body.get("scope")
            if isinstance(_sc, dict) and _sc.get("domain"):
                from loop import proposals as _PRv
                from loop import ruleedit as _REv
                _v = _REv.validate_scope(_sc)
                if not _v.get("ok"):
                    r["proposal"] = {"ok": False, "error": _v.get("error")}
                else:
                    _txt = _REv.describe_scope(_sc)
                    _pr = _PRv.add(
                        sv.CH.rules_store(),
                        None,
                        "",
                        _txt["title"],
                        _txt["body"],
                        why=why,
                        src="ui",
                        allow=_sc,
                    )
                    r["proposal"] = _pr
                    r["scope"] = _sc
            else:
                r["proposal"] = {
                    "ok": False,
                    "error": "这一步没能算出「这类」的范围，只给了这一次许可",
                }
    else:
        mode = _Gg.TTL if str(body.get("mode") or "") == _Gg.TTL else _Gg.ONCE
        r = _Gg.grant(
            sig,
            kind=str(body.get("kind") or ""),
            mode=mode,
            ttl=int(body.get("ttl") or _Gg.DEFAULT_TTL),
            why=why,
            src="ui",
            label=label,
        )
    sid = str(body.get("session") or "").strip()
    if r.get("ok") and sid and act in ("allow", "deny", "never"):
        d = sv._resolve_sid(sid)
        if d is None:
            r["resume"] = {"error": "没有这个会话（许可已经记下了）"}
        else:
            if act in ("allow", "never"):
                word = (
                    "只放行这一次"
                    if r.get("mode") == _Gg.ONCE
                    else "接下来 %d 分钟内不再问" % max(1, round(int(r.get("ttl") or 0) / 60))
                )
                text = (
                    "人已经允许了这一步（%s）：%s\n"
                    "现在**重新执行刚才被拦下的那一步**，"
                    "内容一个字都别改 —— 许可是按内容签名的，"
                    "改了就变成另一步，又要重新问一遍。做完继续原来的活。"
                    % (word, label or sig)
                )
                if act == "never":
                    text += (
                        "\n另外：人把它记成了一条**待采纳**的"
                        "「以后这类都别问」。**它现在还没生效**"
                        "（要人采纳才不问），所以后面同样的动作照旧可能被拦，"
                        "被拦了就照旧等 —— 别当成已经放开了。"
                    )
            else:
                text = (
                    "人**不同意**这一步：%s\n"
                    "不要换个写法再试同一件事（那等于绕过人的决定），"
                    "也不要换别的工具达到同样效果。"
                    "直接给结论：这件事为什么做不到、需要人做什么。"
                    % (label or sig)
                )
            proc = sv._active_proc(d)
            if proc and proc.poll() is None:
                _ctxq = body.get("ctx")
                _q2 = sv._queue_pending(
                    d,
                    proc,
                    "say",
                    {
                        "text": text,
                        "ctx": _ctxq,
                        "internal_grant_resume": True,
                        "_request_id": body.get("_request_id"),
                    },
                )
                r["resume"] = (
                    {"queued": True, "note": "这一轮还在收尾，收完自动接着跑"}
                    if _q2
                    else {"error": "已有其他请求在排队；许可已保存，但本次续跑没有排入"}
                )
            else:
                code, out = sv._continue(d, text, ctx=body.get("ctx"), user_input=False)
                r["resume"] = out if code == 200 else {"error": out}
    if r.get("ok"):
        sv._emit_outbound_event(
            "approval.decided",
            session_id=sid or None,
            payload={"act": act, "sig": sig, "mode": r.get("mode"), "source": "legacy_grant"},
        )
    return handler._json(r, 200 if r.get("ok") else 400)


def post_rule_exception_revoke(handler, body):
    from loop import ruleedit as _REr
    return handler._json(
        _REr.revoke(
            rid=str(body.get("id") or ""),
            domain=str(body.get("domain") or ""),
            key=str(body.get("key") or ""),
        )
    )
