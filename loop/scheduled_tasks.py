"""Local calendar plans and durable dispatch history for the desktop host."""

from contextlib import contextmanager
from datetime import date, datetime, time as wall_time, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import cost, operations, permissions, runtime as RT, scheduled_execution, workbench as W
from .filelock import FileLock, atomic_json, read_text

IN_FLIGHT_SQL = "('queued','dispatching','running','waiting','unknown')"
ACTIVE_SERIAL_SQL = "('dispatching','running','waiting','unknown')"
HARD_ACTIVE_SQL = "('queued','dispatching','running')"
TERMINAL_RUN_STATES = frozenset({"completed", "failed", "skipped", "missed", "stopped"})
OUTCOME_TERMINAL_STATES = frozenset({"completed", "failed", "stopped"})
UNRESOLVED_DISPATCH_STATES = frozenset({"sending", "unknown"})
UNRESOLVED_RUN_STATES = frozenset({"dispatching", "unknown"})
POLL_SECONDS = 0.5
DISPATCH_GRACE_SECONDS = 8
DISPATCH_IN_FLIGHT_GRACE_SECONDS = 30.0
FORCE_STOP_TIMEOUT_SECONDS = 5.0
MAX_QUEUED_EVENTS_PER_PLAN = 8
EVENT_GUARD_CONTEXT_FILENAME = "event-guard-context.json"
MCP_CALL_LEDGER_FILENAME = "mcp-call-ledger.json"
EVENT_TOPIC_RE = re.compile(r"[A-Za-z0-9._:/-]+")
EVENT_ID_RE = re.compile(r"[A-Za-z0-9._:/+@=-]{1,128}")
EVENT_PAYLOAD_MAX_BYTES = 32 * 1024
EVENT_TRIGGERS_MAX_ROWS = 2000
EVENT_IN_PROGRESS_TTL_SECONDS = 60.0
_WAIT_SLOT_CAUSES = frozenset({
    "concurrency_rejected",
    "capacity_full",
    "slot_full",
    "busy",
    "backpressure",
    "slot_limit",
})
_DEGRADED_CAUSES = frozenset({
    "product_unregistered",
    "unregistered_target",
    "invalid_target",
    "network_nas_outage",
    "network_outage",
    "disk_pressure",
    "service_unavailable",
    "unavailable",
    "target_unavailable_write_blocked",
    "unregistered_target_write_blocked",
})
_EVENT_GUARDRAILS_BLOCK = "\n".join([
    "[事件驱动执行约束]",
    "1. 单轮禁止更换幂等键重试写操作：若任意写/派发工具返回并发/容量/空位已满、前置条件不满足、目标不可用或目标未注册等拒单，本轮严禁更换 requestKey / idempotencyKey 或重复调用同一写工具，应直接汇总当前状态并干净结束本轮。",
    "2. 不可用状态的降级排查与占槽核对：若事件载荷表明 targetAvailable=false（available=false）或状态查询工具报错/返回 available=false，切勿在第一步直接退出，也不要假定空闲而强行发起写操作；应调用可用的只读诊断工具（如告警、失败记录、目录/产品清单、隔离/挂起列表等）收集证据，给出根因与人工修复建议后干净结束。即便 available=true，只要 unclosed > 0，在写操作前也必须先通过只读工具核实当前占槽与在途任务情况。",
    "3. 正式参数显式传参及目录核对：调用正式写/派发工具前，先通过只读目录/可用项工具核对目标是否已注册且可用，并按计划说明显式传入必需的限额/配额/批次参数，严禁省略参数而退化为探测默认值。",
])
_ACTIVE_DISPATCH_LOCK = threading.Lock()
_ACTIVE_DISPATCH_RUN_IDS = set()
LOG = logging.getLogger(__name__)


def _zone(name):
    if name == "UTC":
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise W.Problem("invalid_timezone", "时区不可用，请选择 IANA 时区并核对本机时区数据") from error


def _timing(raw):
    if not isinstance(raw, dict):
        raise W.Problem("invalid_schedule", "请选择计划日期与时区")
    frequency = raw.get("frequency")
    if frequency == "event":
        raw_zone = raw.get("timezone")
        if raw_zone is None or raw_zone == "":
            zone = _default_local_timezone()
        else:
            if not isinstance(raw_zone, str) or len(raw_zone) > 80:
                raise W.Problem("invalid_timezone", "请选择 IANA 时区")
            _zone(raw_zone)
            zone = raw_zone
        raw_topic = raw.get("eventTopic")
        topic = None
        if raw_topic is not None and raw_topic != "":
            if not isinstance(raw_topic, str):
                raise W.Problem("invalid_schedule", "事件主题必须是字符串")
            cleaned = raw_topic.strip()
            if cleaned:
                if len(cleaned) > 120 or not EVENT_TOPIC_RE.fullmatch(cleaned):
                    raise W.Problem("invalid_schedule", "事件主题仅支持 1~120 位字母、数字及 ._:/-")
                topic = cleaned
        result = dict(frequency="event", timezone=zone)
        if topic is not None:
            result["eventTopic"] = topic
        return result
    clock, zone = raw.get("time"), raw.get("timezone")
    if (frequency not in ("once", "daily", "weekly") or not isinstance(clock, str)
            or not re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", clock)):
        raise W.Problem("invalid_schedule", "请选择单次、每日、每周或事件触发，并填写有效时间")
    if not isinstance(zone, str) or not zone or len(zone) > 80:
        raise W.Problem("invalid_timezone", "请选择 IANA 时区")
    _zone(zone)
    result = dict(frequency=frequency, timezone=zone)
    try:
        result["time"] = wall_time.fromisoformat(clock).isoformat()
        if frequency == "once":
            day = raw.get("date")
            if not isinstance(day, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                raise ValueError("date")
            result["date"] = date.fromisoformat(day).isoformat()
        if frequency == "weekly":
            weekday = raw.get("weekday")
            if type(weekday) is not int or not 0 <= weekday <= 6:
                raise ValueError("weekday")
            result["weekday"] = weekday
    except ValueError as error:
        raise W.Problem("invalid_schedule", "日期、时间或星期无效") from error
    return result


def _next_time(timing, after):
    if timing.get("frequency") == "event":
        return None
    zone = _zone(timing["timezone"])
    clock = wall_time.fromisoformat(timing["time"])
    today = datetime.fromtimestamp(after, zone).date()
    frequency = timing["frequency"]
    day = date.fromisoformat(timing["date"]) if frequency == "once" else today
    step = 1
    if frequency == "weekly":
        day += timedelta(days=(timing["weekday"] - (today.weekday() + 1)) % 7)
        step = 7
    try:
        while True:
            local = datetime.combine(day, clock)
            instant = int(local.replace(tzinfo=zone, fold=0).timestamp())
            # A spring-forward gap has no corresponding wall time. An autumn
            # fold has two, and the first is the single occurrence for the date.
            exists = datetime.fromtimestamp(instant, zone).replace(tzinfo=None) == local
            if exists and instant > after:
                return instant
            if frequency == "once":
                return None
            day += timedelta(days=step)
    except (OverflowError, OSError, ValueError) as error:
        raise W.Problem("invalid_schedule_time", "计划日期超出本地时区可用范围") from error


def _db_path():
    return W.home() / "scheduled-tasks.sqlite3"


@contextmanager
def _database(write=False):
    db = sqlite3.connect(_db_path(), timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("""CREATE TABLE IF NOT EXISTS plans (
            id TEXT PRIMARY KEY, next_due INTEGER, data TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS due_plans ON plans(next_due)")
        db.execute("""CREATE TABLE IF NOT EXISTS runs (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL, plan_id TEXT NOT NULL, trigger_key TEXT NOT NULL,
            state TEXT NOT NULL, data TEXT NOT NULL, UNIQUE(plan_id, trigger_key)
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS run_history ON runs(plan_id, seq)")
        db.execute("CREATE INDEX IF NOT EXISTS run_states ON runs(state, seq)")
        db.execute("""CREATE TABLE IF NOT EXISTS event_triggers (
            event_id TEXT PRIMARY KEY,
            event_name TEXT NOT NULL,
            created_at REAL NOT NULL,
            result_json TEXT NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS event_triggers_created ON event_triggers(created_at)")
        if write:
            db.execute("BEGIN IMMEDIATE")
        with db:
            yield db
    finally:
        db.close()


def _plan(row):
    return dict(json.loads(row["data"]), nextRunAt=row["next_due"])


def _get_plan(db, ident):
    row = db.execute("SELECT * FROM plans WHERE id=?", (ident,)).fetchone()
    if not row:
        raise W.Problem("schedule_not_found", "计划不存在", 404)
    return _plan(row)


def _save_plan(db, value):
    payload = json.dumps({k: v for k, v in value.items() if k != "nextRunAt"}, ensure_ascii=False)
    db.execute(
        "INSERT INTO plans VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET next_due=excluded.next_due,data=excluded.data",
        (value["id"], value["nextRunAt"], payload),
    )
    return value


def _plan_view(plan):
    if "_binding" in plan:
        return dict({k: v for k, v in plan.items() if k != "_binding"},
                    conversationId=None, bindingPending=True, nextRunAt=None)
    return plan


def _sync_thread_scheduled_budget(conv_id, budget):
    if not conv_id:
        return
    norm = cost.normalize_budget(budget)

    def _apply(reg_data):
        th = (reg_data.get("threads") or {}).get(conv_id)
        if not isinstance(th, dict) or not isinstance(th.get("scheduledRun"), dict):
            return
        if norm is not None:
            th["scheduledRun"]["budget"] = dict(norm)
        else:
            th["scheduledRun"].pop("budget", None)

    try:
        W.change_registry(_apply)
    except Exception:
        pass


def _normalize_plan_budget(raw):
    if raw is None:
        return None
    try:
        return cost.normalize_budget(raw, strict=True)
    except ValueError as error:
        raise W.Problem("invalid_schedule_budget", f"定时任务预算配置无效：{error}") from error


def effective_scheduled_budget(session_id, *, run_id=None):
    """解析指定定时任务会话当前生效的预算（未配置时返回 None，向后兼容不限）。"""
    ident = str(session_id or "").strip()
    if not ident:
        return None
    plan_id = None
    try:
        thread = (W.registry().get("threads") or {}).get(ident)
        if isinstance(thread, dict):
            sched_run = thread.get("scheduledRun")
            if isinstance(sched_run, dict):
                if sched_run.get("budget") is not None:
                    norm = cost.normalize_budget(sched_run.get("budget"))
                    if norm is not None:
                        return norm
                plan_id = sched_run.get("planId") or plan_id
            plan_id = plan_id or thread.get("scheduledPlanId")
    except Exception:
        pass
    if not plan_id or not _db_path().is_file():
        return None
    try:
        with _database() as db:
            if isinstance(run_id, str) and run_id.strip():
                rid = run_id.strip()
                rrow = db.execute(
                    "SELECT data FROM runs WHERE plan_id=? AND ("
                    "json_extract(data,'$.activeRunId')=? OR json_extract(data,'$.runId')=? OR id=?"
                    ") ORDER BY seq DESC LIMIT 1",
                    (plan_id, rid, rid, rid),
                ).fetchone()
                if rrow:
                    rec = json.loads(rrow[0])
                    if isinstance(rec, dict):
                        norm = cost.normalize_budget(rec.get("budget") or (rec.get("plan") or {}).get("budget"))
                        if norm is not None:
                            return norm
            prow = db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
            if prow:
                return cost.normalize_budget(_plan(prow).get("budget"))
    except (sqlite3.Error, ValueError, OSError):
        return None
    return None


def _complete_binding(plan, sv):
    scheduled_execution.materialize(plan, sv)
    if plan.get("budget") is not None:
        _sync_thread_scheduled_budget(plan.get("conversationId"), plan.get("budget"))
    with _database(write=True) as db:
        ready = _get_plan(db, plan["id"])
        reserved = ready.pop("_binding", None)
        if reserved is None:
            return ready
        # Keep the reservation until the create receipt is recoverable as well.
        if receipt := reserved["requestId"]:
            operations.finish(W.P.data_root(), receipt, 201, dict(ready, request_id=receipt))
        return _save_plan(db, ready)


def _recover_bindings(sv):
    with _database() as db:
        plans = [_plan(row) for row in db.execute(
            "SELECT * FROM plans WHERE json_extract(data,'$._binding') IS NOT NULL")]
    for plan in plans:
        try:
            _complete_binding(plan, sv)
        except W.Problem as error:
            LOG.warning("Scheduled conversation binding needs attention (%s)", error.code)


def _expected(value, body):
    expected = body.get("expectedRevision")
    if type(expected) is not int or expected != value["revision"]:
        raise W.Problem("schedule_changed", "计划版本已变化，请重新读取", 409)


def _configure(db, body, previous=None, sv=None):
    if previous is not None:
        _expected(previous, body)
    title, instructions = (body.get(k) for k in ("title", "instructions"))
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
            or not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= 20000
            or "\0" in title or "\0" in instructions):
        raise W.Problem("invalid_schedule", "请填写计划标题与任务说明")
    timing = _timing(body.get("timing"))
    enabled = body.get("enabled", previous["enabled"] if previous else True)
    if type(enabled) is not bool:
        raise W.Problem("invalid_schedule", "启用状态必须是布尔值")
    target, authority = scheduled_execution.confirm_plan(body.get("target"), body.get("authority"), body.get("confirm"))
    model_pid, model_summary = scheduled_execution.confirm_model(body.get("modelProfileId"))
    budget = _normalize_plan_budget(body.get("budget")) if "budget" in body else (
        cost.normalize_budget(previous.get("budget")) if previous else None
    )
    if previous and previous["target"] != target:
        if _conversation_active(previous.get("conversationId"), sv) or db.execute(
            f"SELECT id FROM runs WHERE plan_id=? AND (state IN {HARD_ACTIVE_SQL} "
            "OR (state='unknown' AND json_extract(data,'$.dispatchState') IN ('sending','unknown'))) LIMIT 1",
            (previous["id"],),
        ).fetchone():
            raise W.Problem("schedule_active_run", "定时任务正在执行或待派发，请停止后再修改执行目录", 409)
    if previous and target.get("checkoutConversationId") and target["checkoutConversationId"] == previous.get("conversationId"):
        raise W.Problem("invalid_schedule_target", "请选择实际持有工作树的会话")
    now = time.time()
    next_run = _next_time(timing, now)
    same_timing = previous and timing == previous["timing"]
    if timing["frequency"] != "event" and next_run is None and (not same_timing or (enabled and not previous["enabled"])):
        raise W.Problem("invalid_schedule_time", "请选择未来且在指定时区存在的单次时间")
    if same_timing and previous["enabled"] and enabled:
        next_run = previous["nextRunAt"]
    plan = dict(
        previous or {},
        id=previous["id"] if previous else uuid.uuid4().hex,
        revision=previous["revision"] + 1 if previous else 1,
        createdAt=previous["createdAt"] if previous else now, updatedAt=now,
        title=title.strip(), instructions=instructions.strip(), timing=timing, target=target,
        authority=authority, modelProfileId=model_pid, model=model_summary,
        enabled=enabled, nextRunAt=next_run if enabled else None,
    )
    if budget is not None:
        plan["budget"] = budget
    else:
        plan.pop("budget", None)
    if previous is None:
        plan = scheduled_execution.reserve(plan, body.get("_request_id"))
    return _save_plan(db, plan)


def _set_enabled(db, plan, body):
    _expected(plan, body)
    enabled = body.get("enabled")
    if type(enabled) is not bool:
        raise W.Problem("invalid_schedule", "启用状态必须是布尔值")
    if enabled == plan["enabled"]:
        return plan
    now = time.time()
    next_run = _next_time(plan["timing"], now) if enabled else None
    if enabled and plan["timing"].get("frequency") != "event" and next_run is None:
        raise W.Problem("invalid_schedule_time", "单次计划已过，修改时间后才能启用")
    return _save_plan(db, dict(plan, enabled=enabled, nextRunAt=next_run,
                               revision=plan["revision"] + 1, updatedAt=now))


def plan_exists(plan_id):
    if not isinstance(plan_id, str) or not plan_id.strip():
        return False
    try:
        with _database() as db:
            row = db.execute("SELECT 1 FROM plans WHERE id=? LIMIT 1", (plan_id.strip(),)).fetchone()
            return row is not None
    except sqlite3.Error:
        return True


def _conversation_dir(conv_id, sv=None):
    if not conv_id:
        return None
    if sv is not None and hasattr(sv, "_resolve_sid"):
        resolved = sv._resolve_sid(conv_id)
        if resolved is not None:
            return Path(resolved)
    candidate = W.P.data_root() / "runs" / conv_id
    return candidate if candidate.is_dir() else None


def _conversation_active(conv_id, sv=None):
    directory = _conversation_dir(conv_id, sv)
    if not directory or not directory.is_dir():
        return False
    if RT.status(directory)["active"]:
        return True
    active_proc = getattr(sv, "_active_proc", None) if sv is not None else None
    if callable(active_proc):
        try:
            if active_proc(directory) is not None:
                return True
        except Exception:
            pass
    return False


def _settle_runs(db, plan_id, states, *, reason_code, reason, skip_active_run_id=None, skip_unresolved_dispatch=False):
    placeholders = ",".join("?" for _ in states)
    rows = db.execute(f"SELECT data FROM runs WHERE plan_id=? AND state IN ({placeholders})", (plan_id, *states)).fetchall()
    now, settled = time.time(), 0
    for (raw,) in rows:
        record = json.loads(raw)
        if skip_active_run_id and record.get("activeRunId") == skip_active_run_id:
            continue
        if skip_unresolved_dispatch and record.get("dispatchState") in UNRESOLVED_DISPATCH_STATES:
            continue
        _put_run(
            db, record, state="stopped", endedAt=record.get("endedAt") or now,
            stopRequestedAt=record.get("stopRequestedAt") or now, reasonCode=reason_code, reason=reason,
        )
        settled += 1
    return settled


def _settle_inactive_waiting(db, plan, sv, *, reason_code, reason):
    """Settle dead-process waiting/unknown runs while preserving unresolved dispatches."""
    if _conversation_active(plan.get("conversationId"), sv):
        return 0
    return _settle_runs(
        db, plan["id"], ("waiting", "unknown"),
        reason_code=reason_code, reason=reason, skip_unresolved_dispatch=True,
    )


def _check_plan_not_active(db, plan, sv=None):
    conv_active = _conversation_active(plan.get("conversationId"), sv)
    if conv_active:
        raise W.Problem("schedule_active_run", "关联定时会话仍在运行，请先停止后再删除", 409)
    busy = db.execute(
        f"SELECT id FROM runs WHERE plan_id=? AND state IN {HARD_ACTIVE_SQL} LIMIT 1",
        (plan["id"],),
    ).fetchone()
    if busy:
        raise W.Problem("schedule_active_run", "该定时任务仍有运行中或待派发的任务，请先停止后再删除", 409)


def _child_conversation_ids(conv_id):
    if not conv_id:
        return []
    try:
        return [
            tid
            for tid, t in (W.registry().get("threads") or {}).items()
            if isinstance(t, dict)
            and isinstance(t.get("subtaskOf"), dict)
            and t["subtaskOf"].get("parentId") == conv_id
        ]
    except Exception:
        return []


def _close_warm_pools(conv_id, child_ids=()):
    try:
        from . import cli_warm_pool
    except Exception:
        return
    for target_id in (conv_id, *child_ids):
        if not target_id:
            continue
        try:
            cli_warm_pool.close_conversation_everywhere(target_id, graceful=False)
        except Exception:
            pass


def _revoke_media_streams(conv_id, child_ids=()):
    try:
        from . import media_stream
    except Exception:
        return
    for target_id in (conv_id, *child_ids):
        if not target_id:
            continue
        try:
            media_stream.revoke_conversation(target_id)
        except Exception:
            pass


def _force_stop_plan_conversation(conv_id, sv, *, timeout=None):
    if not conv_id:
        return True
    if timeout is None:
        timeout = FORCE_STOP_TIMEOUT_SECONDS
    directory = _conversation_dir(conv_id, sv)
    thread = W.registry().get("threads", {}).get(conv_id)
    child_ids = _child_conversation_ids(conv_id)
    if sv is not None and thread:
        try:
            with W._lock:
                W.conversation_route(
                    "POST", ["conversations", "threads", conv_id, "stop"], {}, {"stopChildren": True}, sv
                )
        except (W.Problem, OSError, KeyError, ValueError):
            pass
    for target_id in (conv_id, *child_ids):
        t_dir = _conversation_dir(target_id, sv)
        if t_dir and t_dir.is_dir():
            try:
                operations.cancel_waiting_inputs(W.P.data_root(), t_dir)
            except Exception:
                pass
    _close_warm_pools(conv_id, child_ids)
    try:
        from . import subtasks
        if sv is not None:
            subtasks.cancel_all(conv_id, sv, code="user_stop", reason="删除定时任务时强制停止")
    except Exception:
        pass
    try:
        from . import check_sessions
        for job in check_sessions.owned_jobs():
            if (getattr(job, "context", None) or {}).get("sessionId") == conv_id:
                job.cancel.set()
    except Exception:
        pass
    if isinstance(thread, dict) and thread.get("activeDelegation"):
        try:
            from . import delegations
            delegations.stop(conv_id, thread["activeDelegation"], reason="删除定时任务时强制停止")
        except Exception:
            pass

    def _still_busy():
        if _conversation_active(conv_id, sv):
            return True
        if any(_conversation_active(cid, sv) for cid in child_ids):
            return True
        try:
            from . import subtasks
            if any(row["state"] in subtasks.ACTIVE for row in subtasks.listing(conv_id)):
                return True
        except Exception:
            pass
        return False

    def _signal_owned_procs(method_name):
        procs = getattr(sv, "PROCS", None) if sv is not None else None
        if not isinstance(procs, dict):
            return
        for target_id in (conv_id, *child_ids):
            handle = procs.get(target_id)
            if handle is not None and hasattr(handle, "poll") and handle.poll() is None:
                fn = getattr(handle, method_name, None)
                if callable(fn):
                    try:
                        fn()
                    except OSError:
                        pass

    wait_seconds = max(0.1, float(timeout))
    started = time.monotonic()
    deadline = started + wait_seconds
    terminated_owned = False
    killed_owned = False
    while time.monotonic() < deadline:
        if not _still_busy():
            return True
        elapsed = time.monotonic() - started
        if not terminated_owned and elapsed >= wait_seconds * 0.5:
            terminated_owned = True
            _signal_owned_procs("terminate")
        if not killed_owned and elapsed >= wait_seconds * 0.8:
            killed_owned = True
            _signal_owned_procs("kill")
        time.sleep(0.05)
    return not _still_busy()


def _seal_pending_dispatches(db, plan_id):
    """Fence late claims while the plan write transaction prevents new dispatches."""
    pending = [json.loads(row[0]) for row in db.execute("""
        SELECT data FROM runs WHERE plan_id=?
        AND json_extract(data, '$.dispatchState') IN ('sending','unknown')
        AND json_extract(data, '$.dispatchReceiptId') IS NOT NULL
    """, (plan_id,))]
    if not pending:
        return
    # INSERT OR IGNORE competes with operations.claim on the same durable key.
    # A claim that won the race can still launch after a process-only stop check.
    root = W.P.data_root()
    states = operations.reconcile(root, [r["dispatchReceiptId"] for r in pending], seal_missing=True)
    for record in pending:
        key = record["dispatchReceiptId"]
        if states.get(key) in ("not_dispatched", "failed", "completed"):
            continue
        # A crashed owner cannot launch again. A bound unknown receipt also
        # means send already returned. In either case still check the actual
        # conversation below: the child may have outlived its dispatcher.
        if _dispatch_owner_status(record)[0] == "dead":
            continue
        response = (operations.get(root, key) or {}).get("response") or {}
        if (response.get("scheduledRunId") == record["id"]
                and response.get("conversationId") == record.get("conversationId")):
            continue
        raise W.Problem("schedule_active_run", "派发已领取，尚未确认结束，请稍后重试删除", 409)


def _delete_plan(plan_id, body, sv=None):
    body = body if isinstance(body, dict) else {}
    if body.get("confirm") is not True:
        raise W.Problem("confirmation", "请确认删除定时任务计划")
    delete_conversation = body.get("deleteConversation", True)
    if type(delete_conversation) is not bool:
        raise W.Problem("invalid_schedule", "deleteConversation 必须是布尔值")
    force_stop = body.get("forceStop", False)
    if type(force_stop) is not bool:
        raise W.Problem("invalid_schedule", "forceStop 必须是布尔值")

    if force_stop:
        with _database(write=True) as db:
            plan = _get_plan(db, plan_id)
            if "expectedRevision" in body and body.get("expectedRevision") is not None:
                _expected(plan, body)
            conv_id = plan.get("conversationId")
            # 先暂停计划并取消尚未派发的队列项，避免调度器在等待退出的窗口内再次派发。
            if plan.get("enabled") or plan.get("nextRunAt") is not None:
                _save_plan(db, dict(plan, enabled=False, nextRunAt=None))
            _settle_runs(
                db, plan["id"], ("queued",),
                reason_code="user_stopped", reason="删除定时任务时已强制停止",
            )
        stopped_cleanly = _force_stop_plan_conversation(conv_id, sv, timeout=FORCE_STOP_TIMEOUT_SECONDS)
        if conv_id and not stopped_cleanly:
            raise W.Problem(
                "schedule_active_run",
                "强制停止超时，关联定时会话仍在运行（已暂停计划不再触发，请稍后重试删除）",
                409,
            )
        with _database(write=True) as db:
            plan = _get_plan(db, plan_id)
            if "expectedRevision" in body and body.get("expectedRevision") is not None:
                _expected(plan, body)
            conv_id = plan.get("conversationId")
            title = plan.get("title") or ""
            _seal_pending_dispatches(db, plan_id)
            if _conversation_active(conv_id, sv):
                raise W.Problem("schedule_active_run", "关联定时会话仍在运行，请稍后重试删除", 409)
            _settle_runs(
                db, plan["id"], ("queued", "dispatching", "running", "waiting", "unknown"),
                reason_code="user_stopped", reason="删除定时任务时已强制停止",
            )
            db.execute("DELETE FROM runs WHERE plan_id=?", (plan["id"],))
            db.execute("DELETE FROM plans WHERE id=?", (plan["id"],))
    else:
        with _database(write=True) as db:
            plan = _get_plan(db, plan_id)
            if "expectedRevision" in body and body.get("expectedRevision") is not None:
                _expected(plan, body)
            _check_plan_not_active(db, plan, sv)
            _seal_pending_dispatches(db, plan_id)
            conv_id = plan.get("conversationId")
            if _conversation_active(conv_id, sv):
                raise W.Problem("schedule_active_run", "关联定时会话仍在运行，请稍后重试删除", 409)
            title = plan.get("title") or ""
            # 关联进程已退出的非活跃 waiting/unknown 记录自动结为 stopped 后直接删除，避免删除死锁。
            _settle_runs(
                db, plan["id"], ("waiting", "unknown"),
                reason_code="plan_deleted", reason="删除定时任务时已自动结束非活跃等待记录",
            )
            db.execute("DELETE FROM runs WHERE plan_id=?", (plan["id"],))
            db.execute("DELETE FROM plans WHERE id=?", (plan["id"],))

    conversation_deleted = False
    conversation_cleanup_error = None
    if conv_id:
        child_ids = _child_conversation_ids(conv_id)
        if delete_conversation:
            _close_warm_pools(conv_id, child_ids)

        def unbind(data):
            thread = data["threads"].get(conv_id)
            if thread and thread.get("scheduledPlanId") == plan["id"]:
                thread.pop("scheduledPlanId", None)
                if delete_conversation:
                    thread["archived"] = True

        W.change_registry(unbind)
        if delete_conversation and conv_id in W.registry().get("threads", {}):
            from . import archived_conversations
            try:
                archived_conversations.delete(conv_id, {"confirm": True})
                conversation_deleted = True
                _revoke_media_streams(conv_id, child_ids)
            except W.Problem as error:
                conversation_cleanup_error = error.message

    return dict(
        ok=True,
        deleted=plan["id"],
        title=title,
        conversationId=conv_id,
        conversationDeleted=conversation_deleted,
        conversationCleanupError=conversation_cleanup_error,
    )


def _dismiss_waiting(db, plan, sv):
    conv_id = plan.get("conversationId")
    directory = _conversation_dir(conv_id, sv)
    runtime = RT.status(directory) if (directory and directory.is_dir()) else {"active": False}
    conv_active = bool(runtime.get("active"))
    if not conv_active and sv is not None and hasattr(sv, "_active_proc") and directory:
        try:
            conv_active = sv._active_proc(directory) is not None
        except Exception:
            pass
    active_run_id = runtime.get("run_id") if conv_active else None
    waiting_rows = db.execute(
        "SELECT data FROM runs WHERE plan_id=? AND state IN ('waiting','unknown')",
        (plan["id"],),
    ).fetchall()
    if not waiting_rows:
        return {"ok": True, "dismissed": 0}
    dismissed = _settle_runs(
        db,
        plan["id"],
        ("waiting", "unknown"),
        reason_code="user_stopped",
        reason="用户已结束本次等待",
        skip_active_run_id=active_run_id,
    )
    if dismissed == 0 and conv_active:
        raise W.Problem("schedule_active_run", "关联定时会话仍在运行，请先停止当前运行", 409)
    return {"ok": True, "dismissed": dismissed}


def _waiting_info_from_record(plan_id, record, conv_id, sv):
    if _conversation_active(conv_id, sv):
        return None
    return {
        "planId": plan_id,
        "runId": record.get("id"),
        "activeRunId": record.get("activeRunId") or record.get("runId"),
        "reasonCode": record.get("reasonCode"),
        "reason": record.get("reason"),
    }


def waiting_for_plan(plan_id, sv=None):
    if not isinstance(plan_id, str) or not plan_id.strip() or not _db_path().is_file():
        return None
    try:
        with _database() as db:
            row = db.execute(
                "SELECT data FROM runs WHERE plan_id=? AND state IN ('waiting','unknown') ORDER BY seq DESC LIMIT 1",
                (plan_id.strip(),),
            ).fetchone()
            if not row:
                return None
            record = json.loads(row[0])
            conv_id = record.get("conversationId")
            if not conv_id:
                plan_row = db.execute("SELECT data FROM plans WHERE id=? LIMIT 1", (plan_id.strip(),)).fetchone()
                conv_id = json.loads(plan_row[0]).get("conversationId") if plan_row else None
            return _waiting_info_from_record(plan_id.strip(), record, conv_id, sv)
    except (sqlite3.Error, ValueError, KeyError, OSError):
        return None


def waiting_map(sv=None):
    if not _db_path().is_file():
        return {}
    result = {}
    try:
        with _database() as db:
            rows = db.execute(
                "SELECT plan_id, data FROM runs WHERE state IN ('waiting','unknown') ORDER BY seq DESC"
            ).fetchall()
            plan_convs = {}
            for plan_id, raw in rows:
                if plan_id in result:
                    continue
                record = json.loads(raw)
                conv_id = record.get("conversationId")
                if not conv_id:
                    if plan_id not in plan_convs:
                        p_row = db.execute("SELECT data FROM plans WHERE id=? LIMIT 1", (plan_id,)).fetchone()
                        plan_convs[plan_id] = json.loads(p_row[0]).get("conversationId") if p_row else None
                    conv_id = plan_convs[plan_id]
                info = _waiting_info_from_record(plan_id, record, conv_id, sv)
                if info is not None:
                    result[plan_id] = info
    except (sqlite3.Error, ValueError, KeyError, OSError):
        return {}
    return result


def _run(db, plan_id, run_id):
    record = db.execute("SELECT data FROM runs WHERE plan_id=? AND id=?", (plan_id, run_id)).fetchone()
    if not record:
        raise W.Problem("schedule_run_not_found", "运行记录不存在", 404)
    return json.loads(record[0])


def _run_by_id(db, run_id):
    record = db.execute("SELECT data FROM runs WHERE id=?", (run_id,)).fetchone()
    if not record:
        raise W.Problem("schedule_run_not_found", "运行记录不存在", 404)
    return json.loads(record[0])


def _by_trigger(db, plan_id, key):
    record = db.execute("SELECT data FROM runs WHERE plan_id=? AND trigger_key=?", (plan_id, key)).fetchone()
    return json.loads(record[0]) if record else None


def _new_run(db, plan, key, source, *, scheduled_at=None, missed_id=None, missed=False,
             event_block=None, event_meta=None, event_guard_context=None, queue_on_busy=False):
    existing = _by_trigger(db, plan["id"], key)
    if existing is not None:
        return existing
    busy = db.execute(f"SELECT id FROM runs WHERE plan_id=? AND state IN {IN_FLIGHT_SQL} ORDER BY seq ASC LIMIT 1",
                      (plan["id"],)).fetchone()
    now = time.time()
    run_id = uuid.uuid4().hex
    record = dict(
        id=run_id, planId=plan["id"], planRevision=plan["revision"], plan=plan,
        source=source, scheduledAt=scheduled_at, missedRunId=missed_id, triggeredAt=now,
        startedAt=None, endedAt=None, conversationId=None, runId=None, activeRunId=None,
        dispatchReceiptId=None, dispatchState="queued", state="queued", reasonCode=None, reason=None,
        execution=None,
    )
    plan_budget = cost.normalize_budget(plan.get("budget"))
    if plan_budget is not None:
        record["budget"] = plan_budget
    if event_block:
        record["eventBlock"] = event_block
    if event_meta:
        record["eventMeta"] = event_meta
    if isinstance(event_guard_context, dict):
        record["eventGuardContext"] = dict(event_guard_context, scheduledRunId=run_id)
    if missed:
        record.update(state="missed", dispatchState="not_dispatched", endedAt=now,
                      reasonCode="service_unavailable", reason="到点时本地服务未及时运行，等待手动补跑")
    elif busy:
        queued_count = 0
        if queue_on_busy:
            queued_count = db.execute(
                "SELECT COUNT(*) FROM runs WHERE plan_id=? AND state='queued'",
                (plan["id"],),
            ).fetchone()[0]
        if queue_on_busy and queued_count < MAX_QUEUED_EVENTS_PER_PLAN:
            record.update(state="queued", dispatchState="queued", queuedBehindRunId=busy[0])
        else:
            record.update(state="skipped", dispatchState="not_dispatched", endedAt=now,
                          reasonCode="overlap", reason="同一计划已有在途或待核对的运行",
                          blockingRunId=busy[0])
    db.execute("INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
               (record["id"], plan["id"], key, record["state"], json.dumps(record, ensure_ascii=False)))
    return record


def _history(db, plan_id, query, *, sv=None):
    cursor = (query.get("cursor") or [""])[0]
    limit = (query.get("limit") or ["20"])[0]
    if not re.fullmatch(r"[0-9]{1,2}", limit) or not 1 <= int(limit) <= 50:
        raise W.Problem("invalid_limit", "运行历史每页允许 1 至 50 条")
    count = int(limit)
    if cursor:
        match = re.fullmatch(r"([a-f0-9]{32}):([0-9]{1,19})", cursor)
        if not match or match[1] != plan_id or not 1 <= int(match[2]) <= 2**63 - 1:
            raise W.Problem("invalid_cursor", "运行历史游标无效或不属于此计划")
        rows = db.execute("SELECT seq,data FROM runs WHERE plan_id=? AND seq<? ORDER BY seq DESC LIMIT ?",
                          (plan_id, int(match[2]), count + 1)).fetchall()
    else:
        rows = db.execute("SELECT seq,data FROM runs WHERE plan_id=? ORDER BY seq DESC LIMIT ?",
                          (plan_id, count + 1)).fetchall()
    return dict(runs=[_enrich_run_record(json.loads(row["data"]), sv) for row in rows[:count]],
                nextCursor=f"{plan_id}:{rows[count - 1]['seq']}" if len(rows) > count else None)


def _human_trigger(db, plan, action, body, sv=None):
    if action == "run-now":
        request_id = body.get("requestId")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", request_id):
            raise W.Problem("invalid_request_id", "立即运行需要稳定的请求编号")
        key, source = "manual:" + request_id, "manual"
    else:
        request_id = body.get("missedRunId")
        if not isinstance(request_id, str) or not re.fullmatch(r"[a-f0-9]{32}", request_id):
            raise W.Problem("invalid_missed_run", "请选择要补跑的错过记录")
        key, source = "catch_up:" + request_id, "catch_up"
    previous = _by_trigger(db, plan["id"], key)
    if previous is not None:
        return 200, previous
    _expected(plan, body)
    if source == "manual":
        _settle_inactive_waiting(
            db, plan, sv, reason_code="superseded_by_manual",
            reason="收到手动立即运行请求，已自动结束此前非活跃等待记录",
        )
        return 202, _new_run(db, plan, key, source)
    latest = db.execute("""SELECT data FROM runs WHERE plan_id=? AND state='missed'
                        ORDER BY json_extract(data,'$.scheduledAt') DESC, seq DESC LIMIT 1""",
                        (plan["id"],)).fetchone()
    original = json.loads(latest[0]) if latest else None
    if not original or original["id"] != request_id:
        raise W.Problem("missed_changed", "只可补跑此计划最近一次错过，请刷新历史", 409)
    _settle_inactive_waiting(
        db, plan, sv, reason_code="superseded_by_manual",
        reason="收到补跑请求，已自动结束此前非活跃等待记录",
    )
    return 202, _new_run(db, plan, key, source, scheduled_at=original["scheduledAt"], missed_id=request_id)


def _put_run(db, record, **changes):
    updated = dict(record, **changes)
    db.execute("UPDATE runs SET state=?,data=? WHERE id=?",
               (updated["state"], json.dumps(updated, ensure_ascii=False), updated["id"]))
    return updated


def _rejected(code, reason):
    return dict(state="failed", dispatchState="rejected", endedAt=time.time(), reasonCode=code, reason=reason)


def _unknown(code, reason):
    return dict(state="unknown", reasonCode=code, reason=reason)


def _run_had_approval_expired(directory, run_id, checkpoint=None):
    if isinstance(checkpoint, dict) and checkpoint.get("code") == "approval_expired":
        if not run_id or not checkpoint.get("run_id") or checkpoint.get("run_id") == run_id:
            return True
    if run_id and permissions.has_expired_approval_for_run(run_id):
        return True
    if not directory:
        return False
    events_path = Path(directory) / "events.jsonl"
    if not events_path.is_file():
        return False
    try:
        with events_path.open("rb") as stream:
            size = events_path.stat().st_size
            stream.seek(max(0, size - 262144))
            lines = stream.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        row_run = row.get("run_id")
        if run_id and row_run and row_run != run_id:
            continue
        if row.get("act") in ("needs_human", "end") and row.get("code") == "approval_expired":
            return True
    return False


def _read_json_dict(path):
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        data = json.loads(read_text(p))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _clean_short_str(value, limit=500):
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    return cleaned[:limit]


def _extract_event_guard_fields(payload):
    result = dict(
        failureCause=None,
        stationAvailable=None,
        statusError=None,
        unclosed=None,
        targetName=None,
    )
    if not isinstance(payload, dict):
        return result
    nested_event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    nested_station = payload.get("station") if isinstance(payload.get("station"), dict) else None
    nested_status = payload.get("status") if isinstance(payload.get("status"), dict) else None

    for container in (nested_event, payload, nested_station, nested_status):
        if not isinstance(container, dict):
            continue
        for key in ("failureCause", "failure_cause"):
            val = _clean_short_str(container.get(key), limit=120)
            if val is not None:
                result["failureCause"] = val
                break
        if result["failureCause"] is not None:
            break

    for container, keys in (
        (nested_station, ("available",)),
        (nested_status, ("available",)),
        (payload, ("targetAvailable", "stationAvailable", "available")),
    ):
        if not isinstance(container, dict):
            continue
        for key in keys:
            raw = container.get(key)
            if type(raw) is bool:
                result["stationAvailable"] = raw
                break
        if result["stationAvailable"] is not None:
            break

    for container, keys in (
        (nested_station, ("error", "statusError", "status_error")),
        (nested_status, ("error", "statusError", "status_error")),
        (payload, ("statusError", "status_error")),
    ):
        if not isinstance(container, dict):
            continue
        for key in keys:
            val = _clean_short_str(container.get(key), limit=500)
            if val is not None:
                result["statusError"] = val
                break
        if result["statusError"] is not None:
            break

    for container in (nested_station, nested_status, payload):
        if not isinstance(container, dict):
            continue
        raw = container.get("unclosed")
        if type(raw) is int:
            result["unclosed"] = raw
            break

    target_keys = (
        "targetName", "target_name", "itemName", "item_name",
        "productName", "product_name", "product", "target",
    )
    for container in (nested_event, payload):
        if not isinstance(container, dict):
            continue
        for key in target_keys:
            raw = container.get(key)
            if isinstance(raw, dict):
                raw = raw.get("name")
            val = _clean_short_str(raw, limit=200)
            if val is not None:
                result["targetName"] = val
                break
        if result["targetName"] is not None:
            break

    return result


def _build_event_guard_context(*, scheduled_run_id=None, run_id=None, event_name=None, event_id=None, payload=None):
    fields = _extract_event_guard_fields(payload)
    return dict(
        version=1,
        scheduledRunId=scheduled_run_id,
        runId=run_id,
        event=event_name,
        eventId=event_id,
        failureCause=fields["failureCause"],
        stationAvailable=fields["stationAvailable"],
        statusError=fields["statusError"],
        unclosed=fields["unclosed"],
        targetName=fields["targetName"],
        writtenAt=time.time(),
    )


def _write_event_guard_context(directory, context):
    if not directory or not isinstance(context, dict):
        return
    run_dir = Path(directory)
    if not run_dir.is_dir():
        return
    try:
        atomic_json(run_dir / EVENT_GUARD_CONTEXT_FILENAME, context)
    except OSError as error:
        LOG.warning("Unable to persist event guard context (%s)", type(error).__name__)


def _bind_event_guard_context_run_id(directory, *, scheduled_run_id=None, run_id=None, base_context=None):
    if not directory or not run_id:
        return
    run_dir = Path(directory)
    if not run_dir.is_dir():
        return
    existing = _read_json_dict(run_dir / EVENT_GUARD_CONTEXT_FILENAME)
    context = None
    if isinstance(existing, dict) and (
        (scheduled_run_id is not None and existing.get("scheduledRunId") == scheduled_run_id)
        or (scheduled_run_id is None and existing.get("runId") is None)
    ):
        context = dict(existing)
    elif isinstance(base_context, dict):
        context = dict(base_context)
    if context is None:
        return
    context["runId"] = run_id
    if scheduled_run_id is not None:
        context["scheduledRunId"] = scheduled_run_id
    context["writtenAt"] = time.time()
    _write_event_guard_context(run_dir, context)


def _cleanup_unbound_event_guard_context(directory, *, scheduled_run_id=None):
    if not directory:
        return
    ctx_path = Path(directory) / EVENT_GUARD_CONTEXT_FILENAME
    existing = _read_json_dict(ctx_path)
    if not isinstance(existing, dict) or existing.get("runId") is not None:
        return
    if scheduled_run_id is not None and existing.get("scheduledRunId") != scheduled_run_id:
        return
    try:
        ctx_path.unlink()
    except OSError:
        pass


def _compute_run_outcome_summary(directory, record):
    """Derive optional read-only disposition/outcome metadata for a terminal run without mutating state."""
    if not isinstance(record, dict) or record.get("state") not in OUTCOME_TERMINAL_STATES:
        return {}
    run_dir = Path(directory) if directory else None
    native_ids = {
        x.strip()
        for x in (record.get("activeRunId"), record.get("runId"))
        if isinstance(x, str) and x.strip()
    }
    sched_id = record.get("id")

    ledger = None
    if run_dir is not None and native_ids:
        raw_ledger = _read_json_dict(run_dir / MCP_CALL_LEDGER_FILENAME)
        if isinstance(raw_ledger, dict) and raw_ledger.get("runId") in native_ids:
            ledger = raw_ledger

    event_ctx = dict(record["eventGuardContext"]) if isinstance(record.get("eventGuardContext"), dict) else None
    if run_dir is not None:
        disk_ctx = _read_json_dict(run_dir / EVENT_GUARD_CONTEXT_FILENAME)
        if isinstance(disk_ctx, dict) and (
            (sched_id and disk_ctx.get("scheduledRunId") == sched_id)
            or (native_ids and disk_ctx.get("runId") in native_ids)
        ):
            if event_ctx is None:
                event_ctx = dict(disk_ctx)
            else:
                merged = dict(event_ctx)
                for k, v in disk_ctx.items():
                    if v is not None:
                        merged[k] = v
                event_ctx = merged

    calls = [c for c in ((ledger or {}).get("calls") or []) if isinstance(c, dict)]
    blocked_bp = (
        ledger.get("blockedBackpressure")
        if isinstance(ledger, dict) and isinstance(ledger.get("blockedBackpressure"), dict)
        else {}
    )
    last_status_available = (
        ledger.get("lastStatusAvailable")
        if isinstance(ledger, dict) and type(ledger.get("lastStatusAvailable")) is bool
        else None
    )
    station_available = (
        event_ctx.get("stationAvailable")
        if isinstance(event_ctx, dict) and type(event_ctx.get("stationAvailable")) is bool
        else None
    )
    failure_cause = str((event_ctx or {}).get("failureCause") or "").strip().lower()
    status_error = _clean_short_str((event_ctx or {}).get("statusError"), limit=200)

    mutating_ok = [
        c for c in calls
        if c.get("readonly") is False and c.get("ok") is True and not c.get("blocked")
    ]
    dispatched_batch_ids = []
    seen_batches = set()
    for call in mutating_ok:
        candidates = []
        raw_list = call.get("extractedBatchIds")
        if isinstance(raw_list, list):
            candidates.extend(raw_list)
        for key in ("batchId", "batch_id"):
            if call.get(key) is not None:
                candidates.append(call.get(key))
        for raw_bid in candidates:
            bid = _clean_short_str(raw_bid, limit=120)
            if bid and bid not in seen_batches:
                seen_batches.add(bid)
                dispatched_batch_ids.append(bid)

    bp_kinds = {
        str(v.get("kind") or "").strip().lower()
        for v in blocked_bp.values()
        if isinstance(v, dict) and v.get("kind")
    }
    call_rejection_kinds = {
        str(c.get("rejectionKind") or "").strip().lower()
        for c in calls
        if c.get("rejectionKind")
    }
    has_backpressure_block = "mutating_tool_backpressure_blocked" in call_rejection_kinds
    has_wait_slot = bool(
        failure_cause in _WAIT_SLOT_CAUSES
        or (bp_kinds & _WAIT_SLOT_CAUSES)
        or (call_rejection_kinds & _WAIT_SLOT_CAUSES)
        or (has_backpressure_block and not (bp_kinds & _DEGRADED_CAUSES))
    )
    has_degraded = bool(
        last_status_available is False
        or (station_available is False and last_status_available is not True)
        or failure_cause in _DEGRADED_CAUSES
        or (bp_kinds & _DEGRADED_CAUSES)
        or (call_rejection_kinds & _DEGRADED_CAUSES)
    )
    readonly_count = sum(1 for c in calls if c.get("readonly") is True)

    if mutating_ok:
        disposition = "dispatched"
        if dispatched_batch_ids:
            shown = ", ".join(dispatched_batch_ids[:5])
            summary = f"已执行 {len(mutating_ok)} 次写操作并派发批次：{shown}"
        else:
            summary = f"已执行 {len(mutating_ok)} 次写操作"
    elif has_wait_slot:
        disposition = "wait_slot"
        bp_reason = None
        for v in blocked_bp.values():
            if isinstance(v, dict):
                bp_reason = _clean_short_str(v.get("reason"), limit=160)
                if bp_reason:
                    break
        if bp_reason:
            summary = f"检测到并发/空位受限，本轮未重发写操作（{bp_reason}）"
        else:
            summary = "检测到并发/空位受限，本轮未重发写操作，等待后续空位"
    elif has_degraded:
        disposition = "degraded_report"
        hint = failure_cause or status_error or "target_unavailable"
        summary = f"目标不可用或处于降级状态（{hint}），已完成只读排查（{readonly_count} 次只读调用）并中止写操作"
    elif record.get("state") == "failed":
        disposition = "error"
        reason = _clean_short_str(record.get("reason") or record.get("reasonCode"), limit=200) or "运行失败"
        summary = f"运行失败：{reason}"
    else:
        disposition = "no_action"
        if readonly_count > 0:
            summary = f"本轮已完成只读检查（{readonly_count} 次只读调用），未执行写操作"
        else:
            summary = "本轮已结束，未执行写操作"

    return dict(
        disposition=disposition,
        dispatchedBatchIds=dispatched_batch_ids,
        outcomeSummary=summary,
    )


def _compute_run_budget_summary(directory, record):
    """Derive optional budgetUsage/budgetExceeded metadata for a scheduled run without altering state or disposition."""
    if not isinstance(record, dict):
        return {}
    plan_budget = cost.normalize_budget(record.get("budget") or (record.get("plan") or {}).get("budget"))
    run_dir = Path(directory) if directory else None
    native_ids = {
        x.strip()
        for x in (record.get("activeRunId"), record.get("runId"))
        if isinstance(x, str) and x.strip()
    }
    checkpoint = _read_json_dict(run_dir / "session.json") if run_dir is not None else None
    cp_matches = bool(
        isinstance(checkpoint, dict)
        and (not native_ids or checkpoint.get("run_id") in native_ids)
    )
    events = cost._events(run_dir) if run_dir is not None and run_dir.is_dir() else []
    scoped_events = [
        ev for ev in events
        if (not native_ids or ev.get("run_id") in native_ids)
    ]
    llm_events = [ev for ev in scoped_events if cost._is_llm_event(ev)]
    event_exceeded = any(
        ev.get("act") in ("budget_exceeded", "budget_halted") for ev in scoped_events
    )
    cp_budget_usage = checkpoint.get("budgetUsage") if cp_matches and isinstance(checkpoint.get("budgetUsage"), dict) else None
    cp_budget_exceeded = checkpoint.get("budgetExceeded") if cp_matches and type(checkpoint.get("budgetExceeded")) is bool else None

    if llm_events:
        usage = cost.summarize_usage_cost(llm_events)
    elif cp_budget_usage is not None:
        usage = cost.summarize_usage_cost(cp_budget_usage)
    elif plan_budget is not None or event_exceeded or cp_budget_exceeded is not None:
        usage = cost.summarize_usage_cost({})
    else:
        return {}

    exceeded = bool(
        cp_budget_exceeded is True
        or event_exceeded
        or (plan_budget is not None and cost.evaluate_budgets(usage, scheduled_budget=plan_budget)["exceeded"])
    )
    return dict(budgetUsage=usage, budgetExceeded=exceeded)


def _enrich_run_record(record, sv=None):
    if not isinstance(record, dict) or record.get("state") not in OUTCOME_TERMINAL_STATES:
        return record
    directory = _conversation_dir(record.get("conversationId"), sv)
    enriched = record
    if not enriched.get("disposition"):
        outcome = _compute_run_outcome_summary(directory, enriched)
        if outcome:
            enriched = dict(enriched, **outcome)
    if "budgetUsage" not in enriched or "budgetExceeded" not in enriched:
        budget_info = _compute_run_budget_summary(directory, enriched)
        if budget_info:
            enriched = dict(enriched, **budget_info)
    return enriched


def _execution_state(record, sv, handle):
    directory = sv._resolve_sid(record["conversationId"])
    result = _execution_state_raw(record, sv, handle, directory)
    if result and result.get("state") in OUTCOME_TERMINAL_STATES:
        merged = dict(record, **result)
        if "disposition" not in result:
            outcome = _compute_run_outcome_summary(directory, merged)
            if outcome:
                result = dict(result, **outcome)
        if "budgetUsage" not in result or "budgetExceeded" not in result:
            budget_info = _compute_run_budget_summary(directory, merged)
            if budget_info:
                result = dict(result, **budget_info)
    return result


def _execution_state_raw(record, sv, handle, directory):
    if not directory:
        return _unknown("schedule_conversation_missing", "原运行会话不可用，保留分派回执待核对")
    runtime = RT.status(directory)
    checkpoint = W.read(directory / "session.json")
    run_id = record["activeRunId"]
    current = runtime.get("run_id")
    if current != run_id:
        # A reply can create another native L0 run for the same logical task.
        if current and checkpoint.get("run_id") != current and runtime["active"]:
            return {}
        task = checkpoint.get("taskInput") or {}
        if current and checkpoint.get("run_id") == current and task.get("id") == record["runId"]:
            run_id = current
        else:
            # The history of the exact original run can still settle an old
            # dispatch after a distinct task starts in its conversation.
            from . import progress
            try:
                _, evidence = progress.route(record["conversationId"], [], "GET", {"run": [run_id]}, sv)
            except W.Problem:
                evidence = {}
            observed = (evidence.get("run") or {}).get("outcome") if not evidence.get("evidenceIncomplete") else None
            if observed in ("success", "completed"):
                return dict(state="completed", endedAt=record.get("endedAt") or time.time(), reasonCode=None, reason=None)
            if observed in ("error", "stuck", "budget"):
                return dict(state="failed", endedAt=record.get("endedAt") or time.time(),
                            reasonCode="run_failed", reason="原运行的终态记录为失败")
            if _run_had_approval_expired(directory, run_id):
                return dict(state="failed", endedAt=record.get("endedAt") or time.time(),
                            reasonCode="approval_expired", reason="等待人工审批超时，本次定时运行已结束")
            if record.get("state") == "waiting" or observed in ("needs_human", "paused"):
                if runtime["active"]:
                    return {}
                cur_outcome = checkpoint.get("status") if checkpoint.get("run_id") == current else None
                if cur_outcome not in ("success", "completed", "needs_human", "paused", "error", "stuck", "budget",
                                       "startup_failed", "startup_cancelled", "interrupted", "stopped"):
                    cur_outcome = runtime.get("outcome")
                cur_end = runtime.get("finished_at") or time.time()
                rt_state = runtime.get("state")
                if cur_outcome in ("success", "completed") or rt_state == "completed":
                    return dict(state="completed", endedAt=cur_end, reasonCode=None, reason=None)
                if (cur_outcome in ("error", "stuck", "budget", "startup_failed", "startup_cancelled")
                        or rt_state == "failed"):
                    return dict(state="failed", endedAt=cur_end, reasonCode="followup_failed",
                                reason="关联会话后续回复运行失败，原等待已结束")
                if cur_outcome in ("needs_human", "paused"):
                    if _run_had_approval_expired(directory, current, checkpoint):
                        return dict(state="failed", endedAt=cur_end, reasonCode="approval_expired",
                                    reason="等待人工审批超时，本次定时运行已结束")
                    if current:
                        return dict(activeRunId=current, state="waiting", endedAt=None,
                                    reasonCode="response_required", reason="请在关联会话继续")
                if cur_outcome in ("interrupted", "stopped") or rt_state == "interrupted" or record.get("stopRequestedAt"):
                    return dict(state="stopped", endedAt=cur_end, reasonCode="user_stopped",
                                reason="关联会话后续运行已停止，原等待已结束")
                return dict(state="stopped", endedAt=cur_end, reasonCode="superseded",
                            reason="关联会话已开启并结束新轮次，原等待已自动收敛")
            return _unknown("schedule_run_changed", "会话已进入其他运行，原轮未确认收尾")
    if runtime["active"]:
        if permissions.waiting_for_run(run_id):
            return dict(activeRunId=run_id, state="waiting", reasonCode="approval_required", reason="请在关联会话审批")
        return dict(activeRunId=run_id, state="running", reasonCode=None, reason=None)
    outcome = checkpoint.get("status") if checkpoint.get("run_id") == run_id else None
    if outcome not in ("success", "needs_human", "paused", "error", "stuck", "budget"):
        outcome = runtime.get("outcome")
        if not outcome and runtime.get("state") == "waiting_approval":
            outcome = "needs_human"
        if not outcome and handle is not None and RT.confirm_owned_exit(directory, run_id, handle):
            runtime = RT.read(directory)
            outcome = runtime.get("outcome")
    end = runtime.get("finished_at")
    if outcome == "success":
        return dict(activeRunId=run_id, state="completed", endedAt=end, reasonCode=None, reason=None)
    if outcome in ("needs_human", "paused"):
        stopped = bool(record.get("stopRequestedAt"))
        if stopped:
            return dict(activeRunId=run_id, state="stopped", endedAt=end,
                        reasonCode="user_stopped", reason="用户已停止本次运行")
        if _run_had_approval_expired(directory, run_id, checkpoint):
            return dict(activeRunId=run_id, state="failed", endedAt=end or time.time(),
                        reasonCode="approval_expired",
                        reason="等待人工审批超时，本次定时运行已结束")
        return dict(activeRunId=run_id, state="waiting", endedAt=None,
                    reasonCode="response_required", reason="请在关联会话继续")
    if outcome in ("error", "stuck", "budget", "startup_failed", "startup_cancelled"):
        from .evidence_redaction import redact

        why = checkpoint.get("why") if checkpoint.get("run_id") == run_id else None
        reason = redact(why[:1000]) if isinstance(why, str) and why else "关联会话已记录运行失败，请查看原记录"
        return dict(activeRunId=run_id, state="failed", endedAt=end, reasonCode="run_failed",
                    reason=reason)
    return dict(_unknown("schedule_outcome_unknown", "原进程已退出，尚无可核对的运行终态"),
                activeRunId=run_id)


def _request_stop(db, record, body, sv):
    run_id = record["activeRunId"]
    if not run_id or body.get("expectedRunId") != run_id:
        raise W.Problem("schedule_run_changed", "原运行身份未确认或已变化，请刷新后再停止", 409)
    if record["state"] == "stopped":
        return record
    if record["state"] not in ("running", "waiting"):
        raise W.Problem("schedule_run_inactive", "此运行已经结束或仍待核对", 409)
    ident = record["conversationId"]
    directory = sv._resolve_sid(ident)
    runtime = RT.status(directory) if directory else {}
    if runtime.get("run_id") != run_id:
        raise W.Problem("schedule_run_changed", "会话已进入其他运行，请刷新", 409)
    now = time.time()
    if not runtime["active"] and record["state"] == "waiting":
        return _put_run(db, record, state="stopped", endedAt=now, stopRequestedAt=now,
                        reasonCode="user_stopped", reason="用户已结束本次等待")
    if not runtime["active"]:
        raise W.Problem("schedule_run_inactive", "原进程已停止，正在核对运行结果", 409)
    code, response = W.conversation_route("POST", ["conversations", "threads", ident, "stop"], {}, {}, sv)
    if code != 200:
        raise W.Problem(response.get("code", "schedule_stop_failed"), response.get("error", "未能请求停止"), code)
    return _put_run(db, record, stopRequestedAt=now)


def _save_run_if_unchanged(original, **changes):
    if not changes or all(original.get(k) == v for k, v in changes.items()):
        return original
    with _database(write=True) as db:
        row = db.execute(
            "SELECT data FROM runs WHERE plan_id=? AND id=?",
            (original["planId"], original["id"]),
        ).fetchone()
        if not row:
            return original
        current = json.loads(row[0])
        if current == original:
            return _put_run(db, current, **changes)
        return current


def _dispatch_claim_fields(record, plan=None):
    now = time.time()
    fields = dict(
        state="dispatching",
        dispatchState="sending",
        dispatchReceiptId=record.get("dispatchReceiptId") or ("schedule_" + record["id"]),
        dispatchOwnerPid=os.getpid(),
        dispatchOwnerIdentity=RT.identity(os.getpid()),
        dispatchStartedAt=now,
        dispatchGeneration=int(record.get("dispatchGeneration") or 0) + 1,
    )
    conv_id = record.get("conversationId") or (plan.get("conversationId") if isinstance(plan, dict) else None)
    if conv_id:
        fields["conversationId"] = conv_id
    return fields


def _same_dispatch_identity(current, original):
    if current.get("id") != original.get("id") or current.get("planId") != original.get("planId"):
        return False
    orig_receipt = original.get("dispatchReceiptId")
    if orig_receipt is not None and current.get("dispatchReceiptId") != orig_receipt:
        return False
    orig_gen = original.get("dispatchGeneration")
    if orig_gen is not None and current.get("dispatchGeneration") != orig_gen:
        return False
    return True


def _save_dispatch_transition(
    original,
    *,
    allow_states=UNRESOLVED_RUN_STATES,
    allow_dispatch_states=UNRESOLVED_DISPATCH_STATES,
    **changes,
):
    if not changes:
        return original
    with _database(write=True) as db:
        row = db.execute(
            "SELECT data FROM runs WHERE plan_id=? AND id=?",
            (original["planId"], original["id"]),
        ).fetchone()
        if not row:
            return dict(original, state="stopped", dispatchState="not_dispatched",
                        reasonCode="plan_deleted", reason="计划已删除，分派已取消")
        current = json.loads(row[0])
        if current == original:
            if all(current.get(k) == v for k, v in changes.items()):
                return current
            return _put_run(db, current, **changes)
        if not _same_dispatch_identity(current, original):
            return current
        if current.get("state") in TERMINAL_RUN_STATES or current.get("stopRequestedAt"):
            return current
        if (
            current.get("state") not in allow_states
            or current.get("dispatchState") not in allow_dispatch_states
        ):
            return current
        if all(current.get(k) == v for k, v in changes.items()):
            return current
        return _put_run(db, current, **changes)


def _dispatch_owner_status(record):
    """Classify the persisted dispatcher process liveness and age since dispatch started."""
    now = time.time()
    started = record.get("dispatchStartedAt")
    if not isinstance(started, (int, float)):
        started = record.get("triggeredAt")
    age = max(0.0, now - float(started)) if isinstance(started, (int, float)) else float("inf")

    with _ACTIVE_DISPATCH_LOCK:
        if record["id"] in _ACTIVE_DISPATCH_RUN_IDS:
            return "alive", age

    owner_pid = record.get("dispatchOwnerPid")
    owner_identity = record.get("dispatchOwnerIdentity")
    if not isinstance(owner_pid, int) or owner_pid <= 0:
        return "unknown", age

    actual = RT.identity(owner_pid)
    if actual is None:
        return "dead", age
    if actual == "unknown":
        return "unknown", age
    if owner_identity and owner_identity != "unknown" and actual != owner_identity:
        return "dead", age
    return "alive", age


def _resolve_expected_conversation_id(record, expected_conv=None):
    if expected_conv:
        return expected_conv
    if record.get("conversationId"):
        return record["conversationId"]
    plan_snap = record.get("plan")
    if isinstance(plan_snap, dict) and plan_snap.get("conversationId"):
        return plan_snap["conversationId"]
    try:
        with _database() as db:
            row = db.execute("SELECT data FROM plans WHERE id=?", (record["planId"],)).fetchone()
            if row:
                return json.loads(row[0]).get("conversationId")
    except (sqlite3.Error, ValueError):
        pass
    return None


def _reconcile_dispatch_record(
    record,
    sv,
    *,
    receipt=None,
    recover=False,
    allow_pending_wait=True,
    expected_conv=None,
):
    receipt_id = record.get("dispatchReceiptId")
    root = W.P.data_root()
    if receipt is None and receipt_id:
        receipt = operations.get(root, receipt_id)

    conv_id = _resolve_expected_conversation_id(record, expected_conv=expected_conv)
    owner_status, age = _dispatch_owner_status(record)
    within_grace = allow_pending_wait and owner_status == "alive" and age < DISPATCH_IN_FLIGHT_GRACE_SECONDS

    if receipt is None and receipt_id and owner_status == "dead":
        sealed = operations.reconcile(root, [receipt_id], seal_missing=True)
        if sealed.get(receipt_id) == "not_dispatched":
            return _save_dispatch_transition(
                record,
                state="failed",
                dispatchState="not_dispatched",
                endedAt=time.time(),
                reasonCode="schedule_dispatch_aborted",
                reason="派发进程在发送前退出，原请求未发出",
            )
        receipt = operations.get(root, receipt_id)

    if isinstance(receipt, dict):
        r_state = receipt.get("state")
        response = receipt.get("response") or {}
        matched = (
            bool(conv_id)
            and response.get("scheduledRunId") == record["id"]
            and response.get("conversationId") == conv_id
        )
        if r_state == "not_dispatched":
            return _save_dispatch_transition(
                record,
                state="failed",
                dispatchState="not_dispatched",
                endedAt=time.time(),
                reasonCode=response.get("code") or "schedule_dispatch_aborted",
                reason=response.get("error") or "原派发请求未送达，已结束本次尝试",
            )
        if r_state == "completed":
            if matched and response.get("runId"):
                if record.get("source") == "event" or isinstance(record.get("eventGuardContext"), dict):
                    _bind_event_guard_context_run_id(
                        _conversation_dir(conv_id, sv),
                        scheduled_run_id=record["id"],
                        run_id=response["runId"],
                        base_context=record.get("eventGuardContext"),
                    )
                return _save_dispatch_transition(
                    record,
                    conversationId=conv_id,
                    dispatchState="accepted",
                    state="running",
                    runId=response["runId"],
                    activeRunId=response["runId"],
                    startedAt=response.get("startedAt"),
                    reasonCode=None,
                    reason=None,
                )
            return _save_dispatch_transition(
                record,
                dispatchState="unknown",
                **_unknown("schedule_dispatch_unknown", "原分派回执身份不匹配，保留记录待核对"),
            )
        if r_state == "failed":
            if matched:
                return _save_dispatch_transition(
                    record,
                    **_rejected(
                        response.get("code") or "schedule_launch_rejected",
                        response.get("error") or "默认 L0 发送被拒绝",
                    ),
                )
            return _save_dispatch_transition(
                record,
                dispatchState="unknown",
                **_unknown("schedule_dispatch_unknown", "原分派失败回执身份不匹配，保留记录待核对"),
            )
        if r_state == "processing":
            if within_grace:
                return record
            return _save_dispatch_transition(
                record,
                dispatchState="unknown",
                **_unknown("schedule_dispatch_unknown", "原分派结果未确认，保留记录待核对"),
            )
        if r_state == "unknown":
            if not response and within_grace:
                return record
            return _save_dispatch_transition(
                record,
                dispatchState="unknown",
                **_unknown("schedule_dispatch_unknown", "原分派结果未确认，保留记录待核对"),
            )
        if within_grace:
            return record
        return _save_dispatch_transition(
            record,
            dispatchState="unknown",
            **_unknown("schedule_dispatch_unknown", "原分派结果未确认，保留记录待核对"),
        )

    if within_grace:
        return record
    return _save_dispatch_transition(
        record,
        dispatchState="unknown",
        **_unknown("schedule_dispatch_unknown", "原分派结果未确认，保留记录待核对"),
    )


def _dispatch_record(record, sv, *, register_handle=None, handles=None, lock_workbench=False):
    with _database() as db:
        row = db.execute("SELECT * FROM plans WHERE id=?", (record["planId"],)).fetchone()
        if not row:
            return _save_dispatch_transition(
                record, **_rejected("schedule_not_found", "计划已被删除，未发送运行请求")
            )
        current = _plan(row)
    if any(record["plan"][key] != current[key] for key in ("target", "authority")):
        return _save_dispatch_transition(
            record, **_rejected("schedule_authority_changed", "计划授权或目标已修改，请重新触发")
        )
    try:
        if not current.get("conversationId"):
            with _database(write=True) as db:
                current = _save_plan(db, scheduled_execution.reserve(current))
        if "_binding" in current:
            if lock_workbench:
                with W._lock:
                    current = _complete_binding(current, sv)
            else:
                current = _complete_binding(current, sv)
        ident, route_path, body, execution = scheduled_execution.prepare(record, current["conversationId"], sv)
    except W.Problem as error:
        return _save_dispatch_transition(record, **_rejected(error.code, error.message))
    plan_budget = cost.normalize_budget(
        record.get("budget") or (record.get("plan") or {}).get("budget") or current.get("budget")
    )
    if plan_budget is not None:
        execution = dict(execution, budget=plan_budget)
    _sync_thread_scheduled_budget(ident, plan_budget)
    record = _save_dispatch_transition(record, conversationId=ident, execution=execution)
    if (
        record.get("state") in TERMINAL_RUN_STATES
        or record.get("stopRequestedAt")
        or record.get("dispatchState") not in UNRESOLVED_DISPATCH_STATES
    ):
        return record
    request_id = record["dispatchReceiptId"]
    root = W.P.data_root()
    fresh, existing_receipt = operations.claim(root, request_id, route_path, body)
    if not fresh:
        return _reconcile_dispatch_record(
            record,
            sv,
            receipt=existing_receipt,
            allow_pending_wait=True,
            expected_conv=ident,
        )
    pre_directory = _conversation_dir(ident, sv)
    is_event_run = record.get("source") == "event" or isinstance(record.get("eventGuardContext"), dict)
    event_guard_ctx = None
    if is_event_run:
        if isinstance(record.get("eventGuardContext"), dict):
            event_guard_ctx = dict(
                record["eventGuardContext"],
                version=1,
                scheduledRunId=record["id"],
                runId=None,
                writtenAt=time.time(),
            )
        else:
            meta = record.get("eventMeta") if isinstance(record.get("eventMeta"), dict) else {}
            event_guard_ctx = _build_event_guard_context(
                scheduled_run_id=record["id"],
                run_id=None,
                event_name=meta.get("event"),
                event_id=meta.get("eventId"),
                payload=None,
            )
        _write_event_guard_context(pre_directory, event_guard_ctx)
    else:
        _cleanup_unbound_event_guard_context(pre_directory)
    try:
        if lock_workbench:
            deadline = None
            while True:
                with W._lock:
                    status, response = W.conversation_route(
                        "POST", ["conversations", "threads", ident, "send"], {},
                        dict(body, _request_id=request_id), sv, scheduled_start=True)
                if status != 409 or (isinstance(response, dict) and response.get("code") != "launch_busy"):
                    break
                if deadline is None:
                    deadline = time.monotonic() + W._LAUNCH_LOCK_TIMEOUT
                directory_wait = sv._resolve_sid(ident)
                if directory_wait is None or not W._wait_for_launch(directory_wait, deadline):
                    break
        else:
            status, response = W.conversation_route(
                "POST", ["conversations", "threads", ident, "send"], {},
                dict(body, _request_id=request_id), sv, scheduled_start=True)
    except W.Problem as error:
        status, response = error.status, dict(code=error.code, error=error.message)
    bound = dict(scheduledRunId=record["id"], conversationId=ident)
    if status >= 400:
        if is_event_run:
            _cleanup_unbound_event_guard_context(pre_directory, scheduled_run_id=record["id"])
        code = response.get("code", "schedule_launch_rejected")
        reason = response.get("error", "默认 L0 发送被拒绝")
        operations.finish(root, request_id, status, dict(bound, code=code, error=reason))
        return _save_dispatch_transition(record, **_rejected(code, reason))
    directory = sv._resolve_sid(ident)
    runtime = RT.read(directory) if directory else {}
    if not runtime.get("run_id") or not response.get("pid") or runtime.get("pid") != response["pid"]:
        if is_event_run:
            _cleanup_unbound_event_guard_context(directory or pre_directory, scheduled_run_id=record["id"])
        operations.finish(root, request_id, 202, bound, state="unknown")
        return _save_dispatch_transition(record, dispatchState="unknown", **_unknown(
            "schedule_dispatch_unknown", "分派回执与实际运行身份无法核对"))
    run_id = runtime["run_id"]
    if is_event_run:
        _bind_event_guard_context_run_id(
            directory or pre_directory,
            scheduled_run_id=record["id"],
            run_id=run_id,
            base_context=event_guard_ctx,
        )
    started = runtime.get("started_at")
    operations.finish(root, request_id, 200, dict(bound, runId=run_id, startedAt=started))
    procs = getattr(sv, "PROCS", None)
    handle = procs.get(ident) if isinstance(procs, dict) else None
    if handle is not None:
        if callable(register_handle):
            register_handle(record["id"], handle)
        elif handles is not None:
            handles[record["id"]] = handle
    return _save_dispatch_transition(
        record,
        conversationId=ident,
        execution=execution,
        state="running",
        dispatchState="accepted",
        runId=run_id,
        activeRunId=run_id,
        startedAt=started,
        reasonCode=None,
        reason=None,
    )


class Scheduler:
    def __init__(self, sv):
        self.sv = sv
        self.started_at = time.time()
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self._serve, name="local-scheduled-tasks", daemon=True)
        self._handles_lock = threading.Lock()
        self.handles = {}

    def register_handle(self, run_id, handle):
        if not run_id or handle is None:
            return
        with self._handles_lock:
            self.handles[run_id] = handle

    def get_handle(self, run_id):
        with self._handles_lock:
            return self.handles.get(run_id)

    def has_handle(self, run_id):
        with self._handles_lock:
            return run_id in self.handles

    def _snapshot_handles(self):
        with self._handles_lock:
            return list(self.handles.items())

    def _prune_handles(self):
        snapshot = self._snapshot_handles()
        if not snapshot:
            return
        with _ACTIVE_DISPATCH_LOCK:
            active_dispatches = set(_ACTIVE_DISPATCH_RUN_IDS)
        finished = []
        for ident, handle in snapshot:
            if ident in active_dispatches:
                continue
            if handle.poll() is not None:
                finished.append((ident, handle))
        if not finished:
            return
        with self._handles_lock:
            for ident, handle in finished:
                if self.handles.get(ident) is handle:
                    del self.handles[ident]

    def start(self):
        self.worker.start()

    def stop(self):
        self.stopping.set()

    def close(self):
        self.stop()
        if self.worker.ident is not None:
            self.worker.join(timeout=2)

    def _save(self, original, **changes):
        if changes.get("state") in OUTCOME_TERMINAL_STATES:
            conv_id = changes.get("conversationId") or original.get("conversationId")
            directory = _conversation_dir(conv_id, self.sv)
            merged = dict(original, **changes)
            if "disposition" not in changes:
                outcome = _compute_run_outcome_summary(directory, merged)
                if outcome:
                    changes = dict(changes, **outcome)
            if "budgetUsage" not in changes or "budgetExceeded" not in changes:
                budget_info = _compute_run_budget_summary(directory, merged)
                if budget_info:
                    changes = dict(changes, **budget_info)
        _save_run_if_unchanged(original, **changes)

    def _observe(self, recover):
        with _database() as db:
            if recover:
                rows = db.execute(
                    "SELECT data FROM runs WHERE state IN ('dispatching','running','waiting','unknown')"
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT data FROM runs WHERE state IN ('dispatching','running','waiting') "
                    "OR (state='unknown' AND json_extract(data,'$.dispatchState') IN ('sending','unknown') "
                    "AND json_extract(data,'$.dispatchReceiptId') IS NOT NULL)"
                ).fetchall()
        for (raw,) in rows:
            record = json.loads(raw)
            with _ACTIVE_DISPATCH_LOCK:
                if record["id"] in _ACTIVE_DISPATCH_RUN_IDS:
                    continue
            if record.get("dispatchState") in UNRESOLVED_DISPATCH_STATES:
                reconciled = _reconcile_dispatch_record(record, self.sv, recover=recover)
                if (
                    reconciled.get("dispatchState") == "accepted"
                    and reconciled.get("state") in ("running", "waiting")
                    and reconciled.get("activeRunId")
                    and reconciled.get("conversationId")
                ):
                    handle = self.get_handle(reconciled["id"])
                    result = _execution_state(reconciled, self.sv, handle)
                    self._save(reconciled, **result)
                continue
            handle = self.get_handle(record["id"])
            result = _execution_state(record, self.sv, handle)
            self._save(record, **result)
        # A run can publish its terminal checkpoint before its process exits.
        self._prune_handles()

    def _claim_due(self, now):
        before = max(self.started_at, now - DISPATCH_GRACE_SECONDS)
        with _database(write=True) as db:
            for _ in range(100):
                row = db.execute("""SELECT * FROM plans WHERE next_due<=?
                                 AND json_extract(data,'$._binding') IS NULL ORDER BY next_due,id LIMIT 1""",
                                 (now,)).fetchone()
                if not row:
                    return
                plan = _plan(row)
                due = plan["nextRunAt"]
                key = f"time:{due}"
                try:
                    next_run = _next_time(plan["timing"], due)
                except W.Problem as error:
                    if not _by_trigger(db, plan["id"], key):
                        record = _new_run(db, plan, key, "scheduled", scheduled_at=due, missed=True)
                        failure = dict(_rejected(error.code, error.message), dispatchState="not_dispatched")
                        _put_run(db, record, **failure)
                    next_run = None
                else:
                    if due >= before and not _by_trigger(db, plan["id"], key):
                        _settle_inactive_waiting(
                            db, plan, self.sv, reason_code="superseded_by_schedule",
                            reason="到达新的定时触发时刻，已自动结束此前非活跃等待记录",
                        )
                    _new_run(db, plan, key, "scheduled", scheduled_at=due, missed=due < before)
                _save_plan(db, dict(plan, nextRunAt=next_run))

    def _take(self):
        with _database(write=True) as db:
            row = db.execute(
                f"""SELECT r.data FROM runs r
                    WHERE r.state='queued'
                      AND NOT EXISTS (
                          SELECT 1 FROM runs a
                          WHERE a.plan_id = r.plan_id
                            AND a.state IN {ACTIVE_SERIAL_SQL}
                      )
                    ORDER BY r.seq ASC
                    LIMIT 1"""
            ).fetchone()
            if not row:
                return None
            record = json.loads(row[0])
            if record["source"] == "scheduled" and record["scheduledAt"] < self.started_at:
                _put_run(db, record, state="missed", dispatchState="not_dispatched", endedAt=time.time(),
                         reasonCode="service_unavailable", reason="服务重启前到期，原记录尚未分派")
                return None
            plan_row = db.execute("SELECT * FROM plans WHERE id=?", (record["planId"],)).fetchone()
            plan = _plan(plan_row) if plan_row else (
                record.get("plan") if isinstance(record.get("plan"), dict) else None
            )
            return _put_run(db, record, **_dispatch_claim_fields(record, plan))

    def _dispatch(self, record):
        run_id = record["id"]
        with _ACTIVE_DISPATCH_LOCK:
            _ACTIVE_DISPATCH_RUN_IDS.add(run_id)
        try:
            _dispatch_record(record, self.sv, register_handle=self.register_handle, lock_workbench=False)
        finally:
            with _ACTIVE_DISPATCH_LOCK:
                _ACTIVE_DISPATCH_RUN_IDS.discard(run_id)

    def _serve(self):
        owner = FileLock(W.home() / "scheduled-tasks-owner.lock", timeout=0)
        if not owner.acquire():
            return
        try:
            recover = True
            while not self.stopping.is_set():
                if _db_path().is_file():
                    try:
                        if recover:
                            with W._lock:
                                _recover_bindings(self.sv)
                        self._observe(recover)
                        recover = False
                        self._claim_due(time.time())
                        with W._lock:
                            if not self.stopping.is_set():
                                record = self._take()
                                if record:
                                    self._dispatch(record)
                    except (W.Problem, sqlite3.Error, OSError, ValueError, TimeoutError) as error:
                        LOG.warning("Local scheduled tasks deferred (%s)", type(error).__name__)
                self.stopping.wait(POLL_SECONDS)
        finally:
            owner.release()


def _format_event_block(header, *, event, event_id, source=None, message=None, payload=None,
                        include_guardrails=True):
    lines = [header, f"event: {event}"]
    if source:
        lines.append(f"source: {source}")
    if event_id:
        lines.append(f"eventId: {event_id}")
    if message:
        lines.append(f"message: {message}")
    if isinstance(payload, dict):
        fields = _extract_event_guard_fields(payload)
        if fields["failureCause"] is not None:
            lines.append(f"failureCause: {fields['failureCause']}")
        if fields["stationAvailable"] is not None:
            lines.append(f"targetAvailable: {'true' if fields['stationAvailable'] else 'false'}")
        if fields["statusError"] is not None:
            lines.append(f"statusError: {fields['statusError']}")
        if fields["unclosed"] is not None:
            lines.append(f"unclosed: {fields['unclosed']}")
        if fields["targetName"] is not None:
            lines.append(f"targetName: {fields['targetName']}")
    if payload is not None:
        lines.append("payload:")
        lines.append("```json")
        lines.append(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        lines.append("```")
    if include_guardrails:
        lines.append("")
        lines.append(_EVENT_GUARDRAILS_BLOCK)
    return "\n".join(lines)


def _validate_event_trigger_body(body, *, fixed_plan_id=None):
    if not isinstance(body, dict):
        raise W.Problem("invalid_event", "事件触发请求体必须是 JSON 对象", 400)
    allowed = (
        {"event", "eventId", "source", "message", "payload", "mode", "_request_id"}
        if fixed_plan_id is not None
        else {"event", "eventId", "source", "conversationId", "planId", "message", "payload", "mode", "_request_id"}
    )
    if set(body) - allowed:
        raise W.Problem("invalid_event", "事件触发请求包含不支持的字段", 400)

    plan_id = fixed_plan_id
    if plan_id is None and body.get("planId") is not None and body.get("planId") != "":
        raw_pid = body.get("planId")
        if not isinstance(raw_pid, str) or not 1 <= len(raw_pid.strip()) <= 120 or "\0" in raw_pid:
            raise W.Problem("invalid_event", "planId 必须是有效字符串", 400)
        plan_id = raw_pid.strip()

    conv_id = None
    if fixed_plan_id is None and body.get("conversationId") is not None and body.get("conversationId") != "":
        raw_cid = body.get("conversationId")
        if not isinstance(raw_cid, str) or not 1 <= len(raw_cid.strip()) <= 120 or "\0" in raw_cid:
            raise W.Problem("invalid_event", "conversationId 必须是有效字符串", 400)
        conv_id = raw_cid.strip()

    raw_event = body.get("event")
    if raw_event is None or raw_event == "":
        if not plan_id and not conv_id:
            raise W.Problem("invalid_event", "请至少提供 event、planId 或 conversationId 之一", 400)
        event_name = None
    else:
        if not isinstance(raw_event, str):
            raise W.Problem("invalid_event", "event 必须是字符串", 400)
        cleaned_event = raw_event.strip()
        if not cleaned_event or len(cleaned_event) > 120 or not EVENT_TOPIC_RE.fullmatch(cleaned_event):
            raise W.Problem("invalid_event", "event 仅支持 1~120 位字母、数字及 ._:/-", 400)
        event_name = cleaned_event

    raw_event_id = body.get("eventId")
    explicit_event_id = None
    if raw_event_id is not None and raw_event_id != "":
        if not isinstance(raw_event_id, str) or not EVENT_ID_RE.fullmatch(raw_event_id.strip()):
            raise W.Problem("invalid_event", "eventId 须为 1~128 位安全字符", 400)
        explicit_event_id = raw_event_id.strip()

    raw_source = body.get("source")
    source_name = None
    if raw_source is not None and raw_source != "":
        if not isinstance(raw_source, str) or len(raw_source.strip()) > 120 or "\0" in raw_source:
            raise W.Problem("invalid_event", "source 须为 120 字以内的字符串", 400)
        source_name = raw_source.strip() or None

    raw_message = body.get("message")
    message_text = None
    if raw_message is not None and raw_message != "":
        if not isinstance(raw_message, str) or len(raw_message) > 4000 or "\0" in raw_message:
            raise W.Problem("invalid_event", "message 须为 4000 字以内的字符串", 400)
        message_text = raw_message.strip() or None

    payload = body.get("payload")
    if payload is not None:
        if not isinstance(payload, (dict, list)):
            raise W.Problem("invalid_event_payload", "payload 必须是 JSON 对象或数组", 400)
        try:
            encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise W.Problem("invalid_event_payload", "payload 包含无法序列化的 JSON 值", 400) from error
        if len(encoded) > EVENT_PAYLOAD_MAX_BYTES:
            raise W.Problem("invalid_event_payload", "payload 序列化大小不能超过 32 KiB", 400)

    if "mode" in body:
        mode = body.get("mode")
        if mode not in ("queued", "steer", "interrupt_now"):
            raise W.Problem("invalid_event", "mode 仅支持 queued、steer 或 interrupt_now", 400)
        explicit_mode = mode
    else:
        mode = "queued"
        explicit_mode = None

    return dict(
        event=event_name,
        explicit_event_id=explicit_event_id,
        source=source_name,
        plan_id=plan_id,
        conversation_id=conv_id,
        message=message_text,
        payload=payload,
        mode=mode,
        explicit_mode=explicit_mode,
    )


def _is_stale_in_progress_sentinel(stored, created_at):
    owner_pid = stored.get("ownerPid")
    owner_identity = stored.get("ownerIdentity")
    if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid():
        actual = RT.identity(owner_pid)
        if actual is None or (owner_identity and actual != "unknown" and actual != owner_identity):
            return True
    try:
        if (time.time() - float(created_at)) > EVENT_IN_PROGRESS_TTL_SECONDS:
            return True
    except (TypeError, ValueError):
        return True
    return False


def _claim_event_idempotency(event_id, event_name):
    """原子占位 eventId；若已存在终态结果则返回 (False, stored_result)，并发处理中短等待，崩溃/超时占位安全接管。"""
    deadline = time.monotonic() + 5.0
    sentinel = json.dumps({
        "_in_progress": True,
        "ownerPid": os.getpid(),
        "ownerIdentity": RT.identity(os.getpid()),
    })
    while True:
        with _database(write=True) as db:
            row = db.execute(
                "SELECT created_at, result_json FROM event_triggers WHERE event_id=?",
                (event_id,),
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO event_triggers(event_id, event_name, created_at, result_json) VALUES(?,?,?,?)",
                    (event_id, event_name, time.time(), sentinel),
                )
                return True, None
            created_at, raw_json = row[0], row[1]
            stored = json.loads(raw_json)
            if stored.get("_in_progress") and _is_stale_in_progress_sentinel(stored, created_at):
                db.execute(
                    "UPDATE event_triggers SET event_name=?, created_at=?, result_json=? WHERE event_id=?",
                    (event_name, time.time(), sentinel, event_id),
                )
                return True, None
        if not stored.get("_in_progress"):
            return False, stored
        if time.monotonic() >= deadline:
            raise W.Problem("event_in_progress", "相同 eventId 正在处理中，请稍后重试", 409)
        time.sleep(0.05)


def _commit_event_idempotency(event_id, result):
    with _database(write=True) as db:
        db.execute(
            "UPDATE event_triggers SET created_at=?, result_json=? WHERE event_id=?",
            (time.time(), json.dumps(result, ensure_ascii=False), event_id),
        )
        db.execute(
            "DELETE FROM event_triggers WHERE rowid NOT IN ("
            "SELECT rowid FROM event_triggers ORDER BY created_at DESC, rowid DESC LIMIT ?"
            ")",
            (EVENT_TRIGGERS_MAX_ROWS,),
        )


def _release_event_idempotency(event_id):
    try:
        with _database(write=True) as db:
            db.execute("DELETE FROM event_triggers WHERE event_id=?", (event_id,))
    except sqlite3.Error:
        pass


def _broadcast_plan_mismatch(plan, broadcast_topic):
    if "_binding" in plan:
        return "schedule_binding_pending", "定时会话正在恢复，本次广播未派发"
    if plan.get("enabled") is not True:
        return "plan_disabled", "计划已暂停，本次广播未派发"
    timing = plan.get("timing") or {}
    if timing.get("frequency") != "event":
        return "plan_frequency_changed", "计划触发方式已变更，本次广播未派发"
    if timing.get("eventTopic") != broadcast_topic:
        return "plan_topic_changed", "计划事件主题已变更，本次广播未派发"
    return None


def _dispatch_event_to_plan(plan_id, *, event_name, event_id, source, message, payload, sv,
                            broadcast_topic=None, explicit_mode=None):
    event_block = _format_event_block(
        "[外部事件触发]",
        event=event_name,
        event_id=event_id,
        source=source,
        message=message,
        payload=payload,
    )
    event_meta = dict(event=event_name, eventId=event_id, source=source)
    event_guard_context = _build_event_guard_context(
        scheduled_run_id=None,
        run_id=None,
        event_name=event_name,
        event_id=event_id,
        payload=payload,
    )
    queue_on_busy = explicit_mode == "queued"
    key = f"event:{event_id}:{plan_id}"
    dispatched_id = None
    try:
        with _database(write=True) as db:
            row = db.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
            if row is None:
                if broadcast_topic is not None:
                    return dict(
                        kind="plan",
                        targetId=plan_id,
                        queued=False,
                        state="skipped",
                        reasonCode="plan_deleted",
                        error="计划已被删除，本次广播未派发",
                    )
                raise W.Problem("schedule_not_found", "计划不存在", 404)
            plan = _plan(row)
            if broadcast_topic is not None:
                mismatch = _broadcast_plan_mismatch(plan, broadcast_topic)
                if mismatch is not None:
                    reason_code, reason_text = mismatch
                    return dict(
                        kind="plan",
                        targetId=plan_id,
                        queued=False,
                        state="skipped",
                        reasonCode=reason_code,
                        error=reason_text,
                    )
            elif "_binding" in plan:
                raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
            # 若该计划之前有进程已退的僵尸 waiting/unknown 状态，先自动结算再派发，保留 unresolved dispatch 待对账。
            _settle_inactive_waiting(
                db, plan, sv, reason_code="superseded_by_event",
                reason="收到新的外部事件触发，已自动结束此前非活跃等待记录",
            )
            record = _new_run(
                db,
                plan,
                key,
                "event",
                event_block=event_block,
                event_meta=event_meta,
                event_guard_context=event_guard_context,
                queue_on_busy=queue_on_busy,
            )
            should_dispatch = record["state"] == "queued" and not record.get("queuedBehindRunId")
            if should_dispatch:
                # 先登记在途派发集合再落库为 dispatching，确保并发的 Scheduler._observe 绝不误判为 unknown。
                dispatched_id = record["id"]
                with _ACTIVE_DISPATCH_LOCK:
                    _ACTIVE_DISPATCH_RUN_IDS.add(dispatched_id)
                record = _put_run(
                    db,
                    record,
                    **_dispatch_claim_fields(record, plan),
                )
        if should_dispatch:
            scheduler = getattr(sv, "SCHEDULED_TASKS", None) if sv is not None else None
            register_handle = getattr(scheduler, "register_handle", None) if scheduler is not None else None
            handles = (
                scheduler.handles
                if (register_handle is None and scheduler is not None and hasattr(scheduler, "handles"))
                else None
            )
            record = _dispatch_record(
                record,
                sv,
                register_handle=register_handle,
                handles=handles,
                lock_workbench=True,
            )
    finally:
        if dispatched_id is not None:
            with _ACTIVE_DISPATCH_LOCK:
                _ACTIVE_DISPATCH_RUN_IDS.discard(dispatched_id)
    entry = dict(
        kind="plan",
        targetId=plan_id,
        scheduledRunId=record["id"],
        queued=record["state"] == "queued",
        state=record["state"],
    )
    if record.get("queuedBehindRunId"):
        entry["queuedBehindRunId"] = record["queuedBehindRunId"]
    if record.get("runId"):
        entry["runId"] = record["runId"]
    if record.get("state") in ("failed", "skipped", "unknown") and record.get("reason"):
        entry["error"] = record["reason"]
    if record.get("state") in ("failed", "skipped", "unknown") and record.get("reasonCode"):
        entry["reasonCode"] = record["reasonCode"]
    return entry


def _validate_event_conversation(conversation_id):
    thread = W.registry().get("threads", {}).get(conversation_id)
    if not isinstance(thread, dict) or not thread.get("projectless"):
        raise W.Problem("not_found", "目标会话不存在", 404)
    if thread.get("deletionPending"):
        raise W.Problem("archive_cleanup_pending", "目标会话正在删除", 409)
    if thread.get("archived"):
        raise W.Problem("archived_conversation", "目标会话已归档，无法通过外部事件唤醒", 409)
    if thread.get("readonlyEvidence"):
        raise W.Problem("readonly_question", "只读证据会话不支持外部事件唤醒", 403)
    if thread.get("subtaskOf"):
        raise W.Problem("managed_child", "子任务会话不支持直接外部事件唤醒，请唤醒父会话", 403)
    return thread


def _dispatch_event_to_conversation(conversation_id, *, event_name, event_id, source, message, payload, mode, sv):
    text = _format_event_block(
        "[外部事件唤醒]",
        event=event_name,
        event_id=event_id,
        source=source,
        message=message,
        payload=payload,
    )
    send_body = dict(
        text=text,
        mode=mode,
        _request_id=f"evt_{event_id}_{conversation_id}",
    )
    pre_directory = _conversation_dir(conversation_id, sv)
    wrote_guard_ctx = False
    conv_guard_ctx = None
    if pre_directory is not None and not _conversation_active(conversation_id, sv):
        conv_guard_ctx = _build_event_guard_context(
            scheduled_run_id=None,
            run_id=None,
            event_name=event_name,
            event_id=event_id,
            payload=payload,
        )
        _write_event_guard_context(pre_directory, conv_guard_ctx)
        wrote_guard_ctx = True
    deadline = None
    try:
        while True:
            with W._lock:
                status, response = W.conversation_route(
                    "POST", ["conversations", "threads", conversation_id, "send"], {}, send_body, sv
                )
            if status != 409 or (isinstance(response, dict) and response.get("code") != "launch_busy"):
                break
            if deadline is None:
                deadline = time.monotonic() + W._LAUNCH_LOCK_TIMEOUT
            directory_wait = sv._resolve_sid(conversation_id)
            if directory_wait is None or not W._wait_for_launch(directory_wait, deadline):
                break
    except W.Problem as error:
        if wrote_guard_ctx:
            _cleanup_unbound_event_guard_context(pre_directory)
        return dict(
            kind="conversation",
            targetId=conversation_id,
            queued=False,
            state="failed",
            error=error.message,
        )
    if status >= 400:
        if wrote_guard_ctx:
            _cleanup_unbound_event_guard_context(pre_directory)
        return dict(
            kind="conversation",
            targetId=conversation_id,
            queued=False,
            state="failed",
            error=(response.get("error") if isinstance(response, dict) else None) or "唤醒消息发送被拒绝",
        )
    queued = bool(isinstance(response, dict) and response.get("queued"))
    run_id = None
    if not queued:
        directory = _conversation_dir(conversation_id, sv)
        if directory:
            run_id = RT.read(directory).get("run_id")
            if run_id and conv_guard_ctx is not None:
                _bind_event_guard_context_run_id(
                    directory,
                    scheduled_run_id=None,
                    run_id=run_id,
                    base_context=conv_guard_ctx,
                )
    elif wrote_guard_ctx:
        _cleanup_unbound_event_guard_context(pre_directory)
    entry = dict(
        kind="conversation",
        targetId=conversation_id,
        queued=queued,
        state="queued" if queued else "running",
    )
    if run_id:
        entry["runId"] = run_id
    return entry


def trigger_event(body, sv, *, fixed_plan_id=None):
    params = _validate_event_trigger_body(body, fixed_plan_id=fixed_plan_id)
    plan_id = params["plan_id"]
    conv_id = params["conversation_id"]
    event_name = params["event"]

    # 在占用幂等键前先完成目标存在性与资格预检，避免无效请求污染去重表。
    explicit_plan = None
    if plan_id is not None:
        with _database() as db:
            explicit_plan = _get_plan(db, plan_id)
        if "_binding" in explicit_plan:
            raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
        if not event_name:
            event_name = explicit_plan.get("timing", {}).get("eventTopic") or "external.event"
    if conv_id is not None:
        _validate_event_conversation(conv_id)
        if not event_name:
            event_name = "external.event"
    if not event_name:
        event_name = "external.event"

    event_id = params["explicit_event_id"] or ("evt-" + uuid.uuid4().hex[:24])
    claimed, existing = _claim_event_idempotency(event_id, event_name)
    if not claimed:
        return 200, dict(existing, ok=True, eventId=event_id, deduplicated=True)

    try:
        dispatched = []
        if plan_id is not None:
            dispatched.append(
                _dispatch_event_to_plan(
                    plan_id,
                    event_name=event_name,
                    event_id=event_id,
                    source=params["source"],
                    message=params["message"],
                    payload=params["payload"],
                    sv=sv,
                    explicit_mode=params["explicit_mode"],
                )
            )
        if conv_id is not None:
            dispatched.append(
                _dispatch_event_to_conversation(
                    conv_id,
                    event_name=event_name,
                    event_id=event_id,
                    source=params["source"],
                    message=params["message"],
                    payload=params["payload"],
                    mode=params["mode"],
                    sv=sv,
                )
            )
        if plan_id is None and conv_id is None:
            with _database() as db:
                rows = db.execute(
                    "SELECT * FROM plans WHERE json_extract(data,'$._binding') IS NULL ORDER BY rowid ASC"
                ).fetchall()
            matched_ids = []
            for row in rows:
                candidate = _plan(row)
                timing = candidate.get("timing") or {}
                if (
                    candidate.get("enabled") is True
                    and timing.get("frequency") == "event"
                    and timing.get("eventTopic") == event_name
                ):
                    matched_ids.append(candidate["id"])
            for matched_id in matched_ids:
                try:
                    dispatched.append(
                        _dispatch_event_to_plan(
                            matched_id,
                            event_name=event_name,
                            event_id=event_id,
                            source=params["source"],
                            message=params["message"],
                            payload=params["payload"],
                            sv=sv,
                            broadcast_topic=event_name,
                            explicit_mode=params["explicit_mode"],
                        )
                    )
                except W.Problem as error:
                    dispatched.append(
                        dict(
                            kind="plan",
                            targetId=matched_id,
                            queued=False,
                            state="failed",
                            error=error.message,
                        )
                    )
        result = dict(
            ok=True,
            eventId=event_id,
            event=event_name,
            deduplicated=False,
            dispatched=dispatched,
        )
        _commit_event_idempotency(event_id, result)
        return 200, result
    except Exception:
        _release_event_idempotency(event_id)
        raise


def events_route(method, parts, query, body, sv):
    try:
        if method == "POST" and parts == ["trigger"]:
            return trigger_event(body, sv)
    except sqlite3.Error as error:
        raise W.Problem("schedule_storage_unavailable", "事件唤醒存储暂不可用，请稍后重试", 503) from error
    raise W.Problem("not_found", "没有这个事件接口", 404)


def route(method, parts, query, body, sv):
    try:
        if method == "POST" and not parts:
            with _database(write=True) as db:
                reservation = _configure(db, body)
            return 201, _complete_binding(reservation, sv)
        if method == "POST" and len(parts) == 2 and parts[1] == "delete":
            return 200, _delete_plan(parts[0], body, sv)
        if method == "POST" and len(parts) == 2 and parts[1] == "trigger":
            return trigger_event(body, sv, fixed_plan_id=parts[0])
        with _database(method == "POST") as db:
            if not parts:
                return 200, dict(plans=[_plan_view(_plan(row)) for row in db.execute("SELECT * FROM plans ORDER BY rowid DESC")])
            if method == "GET" and len(parts) == 2 and parts[0] == "runs":
                return 200, _enrich_run_record(_run_by_id(db, parts[1]), sv)
            plan = _get_plan(db, parts[0])
            if method == "POST" and "_binding" in plan:
                raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请刷新后再试", 409)
            tail = parts[1:]
            if not tail:
                if method == "GET":
                    return 200, _plan_view(plan)
                saved = _configure(db, body, plan, sv=sv)
                conv_id = saved.get("conversationId")
                if conv_id and not _conversation_active(conv_id, sv):
                    if saved["target"] != plan["target"]:
                        scheduled_execution.rebind_thread(saved, sv)
                        _sync_thread_scheduled_budget(conv_id, saved.get("budget"))
                    else:
                        def _sync_authority(reg_data):
                            th = reg_data.get("threads", {}).get(conv_id)
                            if th and th.get("scheduledPlanId") == saved["id"] and isinstance(th.get("scheduledRun"), dict):
                                th["scheduledRun"]["authority"] = dict(saved["authority"])
                                if saved.get("budget") is not None:
                                    th["scheduledRun"]["budget"] = dict(saved["budget"])
                                else:
                                    th["scheduledRun"].pop("budget", None)
                        W.change_registry(_sync_authority)
                return 200, saved
            if method == "POST" and tail == ["enabled"]:
                return 200, _set_enabled(db, plan, body)
            if method == "POST" and tail == ["dismiss-waiting"]:
                return 200, _dismiss_waiting(db, plan, sv)
            if method == "POST" and tail in (["run-now"], ["catch-up"]):
                return _human_trigger(db, plan, tail[0], body, sv=sv)
            if method == "GET" and tail == ["runs"]:
                return 200, _history(db, plan["id"], query, sv=sv)
            if method == "GET" and len(tail) == 2 and tail[0] == "runs":
                return 200, _enrich_run_record(_run(db, plan["id"], tail[1]), sv)
            if method == "POST" and len(tail) == 3 and tail[0] == "runs" and tail[2] == "stop":
                return 200, _request_stop(db, _run(db, plan["id"], tail[1]), body, sv)
    except sqlite3.Error as error:
        raise W.Problem("schedule_storage_unavailable", "定时任务存储暂不可用，原记录已保留", 503) from error
    raise W.Problem("not_found", "没有这个定时任务接口", 404)


_WEEKDAYS_ZH = ("周日", "周一", "周二", "周三", "周四", "周五", "周六")
_UTC_OFFSET_TIMEZONES = {
    28800: "Asia/Shanghai",
    32400: "Asia/Tokyo",
    0: "UTC",
    3600: "Europe/Berlin",
    7200: "Europe/Athens",
    19800: "Asia/Kolkata",
    -18000: "America/New_York",
    -21600: "America/Chicago",
    -25200: "America/Denver",
    -28800: "America/Los_Angeles",
}


def _default_local_timezone():
    """Infer a valid local IANA timezone without external packages."""
    env_tz = str(os.environ.get("TZ") or "").strip()
    if env_tz:
        try:
            _zone(env_tz)
            return env_tz
        except W.Problem:
            pass
    try:
        offset = datetime.now().astimezone().utcoffset()
        if offset is not None:
            candidate = _UTC_OFFSET_TIMEZONES.get(int(offset.total_seconds()))
            if candidate:
                _zone(candidate)
                return candidate
    except (OSError, ValueError, W.Problem):
        pass
    return "UTC"


def _format_timing_summary(timing):
    freq = timing.get("frequency")
    if freq == "event":
        topic = str(timing.get("eventTopic") or "").strip()
        return f"事件触发 · {topic}" if topic else "仅外部事件/手动触发"
    clock = str(timing.get("time") or "")[:5]
    zone = str(timing.get("timezone") or "UTC")
    if freq == "once":
        return f"单次 {timing.get('date', '')} {clock} ({zone})"
    if freq == "weekly":
        wd = timing.get("weekday")
        label = _WEEKDAYS_ZH[wd] if isinstance(wd, int) and 0 <= wd <= 6 else str(wd)
        return f"每周{label} {clock} ({zone})"
    return f"每天 {clock} ({zone})"


def _validate_agent_caller(ident):
    """Ensure only ordinary, live, non-scheduled user conversations can use scheduled-task tools."""
    data = W.registry()
    thread = (data.get("threads") or {}).get(ident)
    if not isinstance(thread, dict) or not thread.get("projectless"):
        raise W.Problem("schedule_agent_denied", "当前会话不支持定时任务工具", 403)
    if any(thread.get(k) for k in ("readonlyEvidence", "subtaskOf", "archived", "scheduledRun", "scheduledPlanId")):
        raise W.Problem("schedule_agent_denied", "子任务、只读追问、已归档或定时任务运行期间不能操作定时计划", 403)
    return data, thread


def _active_project_by_ref(data, raw_ref):
    cleaned = str(raw_ref or "").strip()
    if not cleaned:
        raise W.Problem("invalid_schedule_target", "project_id 不能为空字符串")
    active = [
        p for p in (data.get("projects") or {}).values()
        if isinstance(p, dict) and p.get("id") and p.get("kind") != "subtask" and not p.get("removed")
    ]
    for proj in active:
        if proj["id"] == cleaned:
            return proj
    matches = [p for p in active if str(p.get("name") or "").strip().casefold() == cleaned.casefold()]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise W.Problem("ambiguous_project", f"存在多个名为「{cleaned}」的活跃项目，请改传项目 ID")
    raise W.Problem("schedule_project_unavailable", f"未找到活跃项目「{cleaned}」", 404)


def _target_display(data, target):
    pid = target.get("projectId") if isinstance(target, dict) else None
    tpath = (target.get("path") or target.get("workingDirectory")) if isinstance(target, dict) else None
    if not pid:
        return (f"本地目录（{Path(tpath).name or tpath}）", tpath) if tpath else ("普通会话（独立定时工作目录）", None)
    proj = (data.get("projects") or {}).get(pid)
    pname = str(proj.get("name") or pid) if isinstance(proj, dict) else str(pid)
    branch = target.get("branch") if isinstance(target, dict) else None
    return (f"{pname}（工作树 {branch}）" if branch else pname), tpath


def _model_display(model_summary, *, include_effective_main=False):
    if isinstance(model_summary, dict) and (model_summary.get("name") or model_summary.get("model")):
        name = str(model_summary.get("name") or "").strip()
        model = str(model_summary.get("model") or "").strip()
        if name and model and name.casefold() != model.casefold():
            return f"{name} · {model}"
        return model or name
    if include_effective_main:
        try:
            from . import models as M
            eff = M.resolve("main")
            eff_model = str(eff.get("model") or "").strip()
            if eff_model:
                return f"跟随当前主模型（{eff_model}）"
        except Exception:
            pass
    return "跟随当前主模型"


def _resolve_agent_model_profile(raw_ref):
    """Resolve optional model_profile_id by profile ID, exact name, or unique model ID."""
    if raw_ref is None or raw_ref == "":
        return None, None
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        raise W.Problem("invalid_schedule_model", "model_profile_id 必须是非空字符串或省略")
    cleaned = raw_ref.strip()
    if cleaned.lower() in {"default", "main", "none"}:
        return None, None
    if cleaned.lower().startswith("cli:"):
        return scheduled_execution.confirm_model("cli:" + cleaned[4:])
    from . import models as M

    data = M.load()
    if data.get("error"):
        raise W.Problem("schedule_model_unavailable", "模型配置暂不可读取，请稍后重试", 409)
    ready_profiles = [
        p for p in data.get("profiles", [])
        if p.get("id") and p.get("base_url") and p.get("api_key") and p.get("model")
    ]
    for p in ready_profiles:
        if p["id"] == cleaned:
            return scheduled_execution.confirm_model(p["id"])
    by_name = [p for p in ready_profiles if str(p.get("name") or "").strip().casefold() == cleaned.casefold()]
    if len(by_name) == 1:
        return scheduled_execution.confirm_model(by_name[0]["id"])
    by_model = [p for p in ready_profiles if str(p.get("model") or "").strip().casefold() == cleaned.casefold()]
    if len(by_model) == 1:
        return scheduled_execution.confirm_model(by_model[0]["id"])
    if len(by_name) > 1 or len(by_model) > 1:
        raise W.Problem("ambiguous_schedule_model", f"存在多个匹配「{cleaned}」的模型档案，请改传 list_scheduled_tasks 返回的具体档案 ID")
    raise W.Problem("schedule_model_unavailable", f"未找到可用的模型档案「{cleaned}」，请先调 list_scheduled_tasks 查看 availableModels", 404)


def _plan_summary(data, plan):
    view = _plan_view(plan)
    target_label, target_path = _target_display(data, view.get("target") or {})
    raw_instructions = str(view.get("instructions") or "").strip()
    instructions = raw_instructions[:2000]
    return dict(
        id=view["id"],
        revision=view["revision"],
        title=view["title"],
        instructions=instructions,
        **({"instructionsTruncated": True} if len(raw_instructions) > 2000 else {}),
        enabled=view["enabled"],
        timing=view["timing"],
        timingSummary=_format_timing_summary(view["timing"]),
        nextRunAt=view.get("nextRunAt"),
        conversationId=view.get("conversationId"),
        bindingPending=bool(view.get("bindingPending")),
        modelProfileId=view.get("modelProfileId"),
        model=view.get("model"),
        modelLabel=_model_display(view.get("model")),
        target=dict(
            projectId=(view.get("target") or {}).get("projectId"), label=target_label, path=target_path,
            branch=(view.get("target") or {}).get("branch"),
            **({"workingDirectory": (view.get("target") or {}).get("workingDirectory")}
               if (view.get("target") or {}).get("workingDirectory") else {}),
        ),
        authority=dict(
            mode=(view.get("authority") or {}).get("mode"),
            write=bool((view.get("authority") or {}).get("write")),
            execute=bool((view.get("authority") or {}).get("execute")),
            **({"independent": True} if (view.get("authority") or {}).get("independent") is True else {}),
        ),
        **({"budget": view["budget"]} if view.get("budget") else {}),
    )


def _resolve_agent_target(data, ident, thread, args):
    target_scope = args.get("target_scope", "current")
    if target_scope not in ("current", "project", "ordinary"):
        raise W.Problem("invalid_schedule_target", "target_scope 仅支持 current、project 或 ordinary")
    use_wt = args.get("use_current_worktree", False)
    if type(use_wt) is not bool:
        raise W.Problem("invalid_schedule_target", "use_current_worktree 必须是布尔值")
    raw_pid = args.get("project_id")
    if raw_pid is not None and not isinstance(raw_pid, str):
        raise W.Problem("invalid_schedule_target", "project_id 必须是字符串")
    if "working_directory" in args and "workingDirectory" in args and args["working_directory"] != args["workingDirectory"]:
        raise W.Problem("invalid_schedule_target", "working_directory 与 workingDirectory 不能冲突")
    raw_wd = args.get("working_directory") if "working_directory" in args else args.get("workingDirectory")
    if raw_wd is not None and not isinstance(raw_wd, str):
        raise W.Problem("invalid_schedule_target", "working_directory 必须是字符串")
    cleaned_wd = raw_wd.strip() if isinstance(raw_wd, str) and raw_wd.strip() else None

    if cleaned_wd is not None:
        if target_scope == "project" or raw_pid or use_wt:
            raise W.Problem("invalid_schedule_target", "指定 working_directory 时不能同时指定项目或工作树")
        return dict(projectId=None, workingDirectory=cleaned_wd)
    if target_scope == "ordinary":
        if raw_pid or use_wt:
            raise W.Problem("invalid_schedule_target", "ordinary 目标不能同时指定 project_id 或 use_current_worktree")
        return dict(projectId=None)

    if raw_pid is not None:
        proj = _active_project_by_ref(data, raw_pid)
        pid = proj["id"]
    else:
        pid = thread.get("projectId")
        if not pid:
            if target_scope == "project" or use_wt:
                raise W.Problem("invalid_schedule_target", "当前会话未绑定项目，请指定 project_id 或使用 target_scope=\"ordinary\"")
            return dict(projectId=None)
        proj = (data.get("projects") or {}).get(pid)
        if not isinstance(proj, dict) or proj.get("removed"):
            raise W.Problem("schedule_project_unavailable", "当前会话关联的项目不可用", 409)

    resource_id = proj.get("folderResourceId")
    if not isinstance(resource_id, str) or not resource_id:
        raise W.Problem("invalid_schedule_target", "目标项目未绑定主代码目录")
    target = dict(projectId=pid, resourceId=resource_id)
    if use_wt:
        if thread.get("projectId") != pid:
            raise W.Problem("invalid_schedule_target", "use_current_worktree 仅适用于当前会话所属项目")
        binding = (thread.get("codeWorktrees") or {}).get(resource_id) or {}
        if not binding.get("active"):
            raise W.Problem("invalid_schedule_target", "当前会话尚未激活独立工作树，可将 use_current_worktree 设为 false")
        target["checkoutConversationId"] = ident
    return target


def _agent_list(ident, args):
    allowed = {"plan_id", "runs_limit"}
    if not isinstance(args, dict) or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "list_scheduled_tasks 仅接受可选参数 plan_id 和 runs_limit")
    data, _ = _validate_agent_caller(ident)
    plan_id = args.get("plan_id")
    if plan_id is not None and (not isinstance(plan_id, str) or not plan_id.strip()):
        raise W.Problem("invalid_arguments", "plan_id 必须是非空字符串")
    runs_limit = args.get("runs_limit", 5)
    if type(runs_limit) is not int or not 1 <= runs_limit <= 20:
        raise W.Problem("invalid_arguments", "runs_limit 必须是 1 至 20 的整数")

    local_tz = _default_local_timezone()
    now_iso = datetime.now(_zone(local_tz)).isoformat(timespec="seconds")
    default_prof = permissions.default_profile()
    available_models = []
    try:
        from . import models as M
        pub = M.public()
        main_pid = pub.get("main") or ""
        available_models = [
            dict(id=p["id"], name=p.get("name") or p.get("model") or p["id"], model=p.get("model") or "",
                 providerName=p.get("provider_name") or "", isDefaultMain=(p["id"] == main_pid))
            for p in (pub.get("profiles") or []) if p.get("id") and p.get("model") and p.get("has_key")
        ]
    except Exception:
        available_models = []
    with _database() as db:
        plans = [_plan(row) for row in db.execute("SELECT * FROM plans ORDER BY rowid DESC")]
        selected, runs = None, None
        if plan_id is not None:
            selected = _get_plan(db, plan_id.strip())
            runs = _history(db, selected["id"], {"limit": [str(runs_limit)]})["runs"]
    result = dict(
        ok=True, localTimezone=local_tz, nowIso=now_iso, defaultPermissionMode=default_prof["mode"],
        availableModels=available_models, plans=[_plan_summary(data, p) for p in plans],
    )
    if selected is not None:
        result["selectedPlan"] = _plan_summary(data, selected)
        result["runs"] = [
            dict(
                id=r.get("id"), state=r.get("state"), dispatchState=r.get("dispatchState"), source=r.get("source"),
                scheduledAt=r.get("scheduledAt"), triggeredAt=r.get("triggeredAt"), startedAt=r.get("startedAt"),
                endedAt=r.get("endedAt"), conversationId=r.get("conversationId"), runId=r.get("runId"),
                reasonCode=r.get("reasonCode"), reason=r.get("reason"),
                **({"queuedBehindRunId": r["queuedBehindRunId"]} if r.get("queuedBehindRunId") else {}),
                **({"disposition": r["disposition"]} if r.get("disposition") else {}),
                **({"dispatchedBatchIds": r["dispatchedBatchIds"]} if r.get("dispatchedBatchIds") is not None else {}),
                **({"outcomeSummary": r["outcomeSummary"]} if r.get("outcomeSummary") else {}),
                **({"budgetUsage": r["budgetUsage"]} if isinstance(r.get("budgetUsage"), dict) else {}),
                **({"budgetExceeded": r["budgetExceeded"]} if type(r.get("budgetExceeded")) is bool else {}),
            )
            for r in (runs or [])
        ]
    return result


def _agent_create(ident, args, sv, validate_live):
    from . import agent_gateway
    from .evidence_redaction import redact
    from .tools import current_call

    allowed = {
        "title", "instructions", "frequency", "time", "date", "weekday", "timezone", "event_topic",
        "enabled", "target_scope", "project_id", "use_current_worktree", "working_directory", "workingDirectory",
        "mode", "write", "execute", "model_profile_id", "budget",
    }
    if not isinstance(args, dict) or not {"title", "instructions", "frequency"} <= args.keys() or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "create_scheduled_task 需要 title、instructions、frequency（定时类需提供 time），可选 event_topic/date/weekday/timezone/enabled/target_scope/project_id/use_current_worktree/working_directory/mode/write/execute/model_profile_id")
    validate_live()
    data, thread = _validate_agent_caller(ident)
    title, instructions = args.get("title"), args.get("instructions")
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
            or not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= 20000
            or "\0" in title or "\0" in instructions):
        raise W.Problem("invalid_schedule", "请填写 1~100 字计划标题与 1~20000 字任务说明")
    enabled = args.get("enabled", True)
    if type(enabled) is not bool:
        raise W.Problem("invalid_schedule", "enabled 必须是布尔值")

    raw_timing = dict(frequency=args.get("frequency"), timezone=args.get("timezone") or _default_local_timezone())
    for src_key, dst_key in (("time", "time"), ("event_topic", "eventTopic"), ("date", "date"), ("weekday", "weekday")):
        if args.get(src_key) is not None:
            raw_timing[dst_key] = args[src_key]
    timing = _timing(raw_timing)
    if timing["frequency"] != "event" and _next_time(timing, time.time()) is None:
        raise W.Problem("invalid_schedule_time", "请选择未来且在指定时区存在的单次时间")

    target_selection = _resolve_agent_target(data, ident, thread, args)
    has_project = bool(target_selection.get("projectId"))
    default_prof, caller_prof = permissions.default_profile(), permissions.profile(ident)
    expected_perm_rev = default_prof["revision"]
    proposal_ceiling = max(default_prof["mode"], caller_prof["mode"], key=permissions.RANK.__getitem__)
    mode = args.get("mode") if args.get("mode") is not None else caller_prof["mode"]
    default_cap = mode in ("full", "auto")
    write_flag = args["write"] if ("write" in args and args["write"] is not None) else default_cap
    exec_flag = args["execute"] if ("execute" in args and args["execute"] is not None) else default_cap
    authority_req = dict(mode=mode, expectedRevision=expected_perm_rev, write=write_flag, execute=exec_flag)

    preview_target, preview_ceiling = scheduled_execution.confirm_plan(
        target_selection, authority_req, confirmed=True, max_mode=proposal_ceiling,
    )
    if preview_ceiling.get("independent") is True:
        authority_req["independent"] = True
    model_pid, model_summary = _resolve_agent_model_profile(args.get("model_profile_id"))
    plan_budget = _normalize_plan_budget(args.get("budget")) if "budget" in args else None
    target_label, target_path = _target_display(data, preview_target)

    action_payload = dict(
        kind="scheduled-task-create", tool="create_scheduled_task", title=redact(title.strip()), enabled=enabled,
        timing=timing, timingSummary=_format_timing_summary(timing), targetLabel=redact(target_label),
        targetPath=target_path, hasProject=has_project, modelProfileId=model_pid,
        modelLabel=redact(_model_display(model_summary, include_effective_main=True)),
        authority=dict(
            mode=preview_ceiling["mode"], write=preview_ceiling["write"], execute=preview_ceiling["execute"],
            **({"independent": True} if preview_ceiling.get("independent") is True else {}),
        ),
        instructionsPreview=redact(instructions.strip()[:500]),
        **({"workingDirectory": preview_target["workingDirectory"]} if preview_target.get("workingDirectory") else {}),
        **({"budget": plan_budget} if plan_budget is not None else {}),
    )

    def live_check():
        validate_live()
        _validate_agent_caller(ident)
        if permissions.default_profile()["revision"] != expected_perm_rev:
            raise W.Problem("permission_changed", "当前权限已变化，请重新核对定时计划", 409)
        if model_pid:
            scheduled_execution.confirm_model(model_pid)

    grant_id = permissions.authorize(action_payload, human_only=True, validate_live=live_check)

    live_check()
    overrides = permissions.request_overrides(grant_id)
    effective_model_pid = overrides["modelProfileId"] if "modelProfileId" in overrides else model_pid
    effective_enabled = enabled
    if "enabled" in overrides:
        if type(overrides["enabled"]) is not bool:
            raise W.Problem("invalid_schedule", "enabled 必须是布尔值")
        effective_enabled = overrides["enabled"]
    effective_target = dict(target_selection)
    if "workingDirectory" in overrides and not has_project:
        ov_wd = overrides["workingDirectory"]
        if ov_wd is None or (isinstance(ov_wd, str) and not ov_wd.strip()):
            effective_target.pop("workingDirectory", None)
        elif isinstance(ov_wd, str):
            effective_target["workingDirectory"] = ov_wd.strip()
        else:
            raise W.Problem("invalid_schedule_target", "workingDirectory 必须是字符串或 null")
    effective_authority_req = dict(authority_req)
    authority_overridden = False
    if isinstance(overrides.get("authority"), dict):
        ov_auth = overrides["authority"]
        candidate_authority = dict(
            mode=ov_auth["mode"], expectedRevision=expected_perm_rev,
            write=bool(ov_auth["write"]), execute=bool(ov_auth["execute"]),
        )
        if type(ov_auth.get("independent")) is bool:
            candidate_authority["independent"] = ov_auth["independent"]
        elif preview_ceiling.get("independent") is True and ov_auth["mode"] == preview_ceiling["mode"]:
            candidate_authority["independent"] = True
        _, confirmed_ceiling = scheduled_execution.confirm_plan(
            effective_target, candidate_authority, confirmed=True, allow_independent=True,
        )
        if confirmed_ceiling.get("independent") is True:
            candidate_authority["independent"] = True
        effective_authority_req = candidate_authority
        authority_overridden = (
            confirmed_ceiling["mode"] != preview_ceiling["mode"]
            or confirmed_ceiling["write"] != preview_ceiling["write"]
            or confirmed_ceiling["execute"] != preview_ceiling["execute"]
        )
    call = current_call() or {}
    req_id = agent_gateway.request_id(call) if {"sessionId", "runId", "actionId"} <= call.keys() else None
    body = dict(
        title=title.strip(), instructions=instructions.strip(), timing=timing, enabled=effective_enabled,
        target=effective_target, authority=effective_authority_req, modelProfileId=effective_model_pid, confirm=True,
    )
    if plan_budget is not None:
        body["budget"] = plan_budget
    if req_id:
        body["_request_id"] = req_id
    with _database(write=True) as db:
        reservation = _configure(db, body)
    ready = _complete_binding(reservation, sv)
    summary = _plan_summary(W.registry(), ready)
    result = dict(
        ok=True, plan=summary, authority=summary["authority"], approvalRef=grant_id,
        notice=(
            "定时任务已创建并绑定专属会话（用户在审批时已调整权限上限，请以返回的 authority 为准）；可前往左侧「定时任务」查看，或经审批调用 run_scheduled_task_now 立即试跑。"
            if authority_overridden
            else "定时任务已创建并绑定专属会话；可前往左侧「定时任务」查看，或经审批调用 run_scheduled_task_now 立即试跑。"
        ),
    )
    if authority_overridden:
        result["authorityOverridden"] = True
    return result


def _agent_run_now(ident, args, validate_live, sv=None):
    from . import agent_gateway
    from .evidence_redaction import redact
    from .tools import current_call

    allowed = {"plan_id", "expected_revision"}
    if not isinstance(args, dict) or "plan_id" not in args or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "run_scheduled_task_now 需要 plan_id，可选 expected_revision")
    plan_id = args.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise W.Problem("invalid_arguments", "plan_id 必须是非空字符串")
    plan_id = plan_id.strip()
    explicit_rev = args.get("expected_revision")
    if explicit_rev is not None and type(explicit_rev) is not int:
        raise W.Problem("invalid_arguments", "expected_revision 必须是整数")

    validate_live()
    data, _ = _validate_agent_caller(ident)
    with _database() as db:
        plan = _get_plan(db, plan_id)
    if "_binding" in plan:
        raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
    if explicit_rev is not None and explicit_rev != plan["revision"]:
        raise W.Problem("schedule_changed", "计划版本已变化，请重新读取", 409)
    target_rev = plan["revision"]
    target_label, target_path = _target_display(data, plan.get("target") or {})

    action_payload = dict(
        kind="scheduled-task-run",
        tool="run_scheduled_task_now",
        planId=plan["id"],
        revision=target_rev,
        title=redact(plan["title"]),
        timingSummary=_format_timing_summary(plan["timing"]),
        targetLabel=redact(target_label),
        targetPath=target_path,
        modelProfileId=plan.get("modelProfileId"),
        modelLabel=redact(_model_display(plan.get("model"), include_effective_main=True)),
        authority=dict(
            mode=(plan.get("authority") or {}).get("mode"),
            write=bool((plan.get("authority") or {}).get("write")),
            execute=bool((plan.get("authority") or {}).get("execute")),
        ),
        instructionsPreview=redact(str(plan.get("instructions") or "")[:500]),
    )

    def live_check():
        validate_live()
        _validate_agent_caller(ident)
        with _database() as db:
            current_plan = _get_plan(db, plan_id)
        if "_binding" in current_plan or current_plan["revision"] != target_rev:
            raise W.Problem("schedule_changed", "计划在等待批准期间发生变化，请重新读取后确认", 409)

    grant_id = permissions.authorize(action_payload, human_only=True, validate_live=live_check)

    live_check()
    call = current_call() or {}
    req_id = (
        agent_gateway.request_id(call)
        if {"sessionId", "runId", "actionId"} <= call.keys()
        else ("manual-" + uuid.uuid4().hex[:24])
    )
    with _database(write=True) as db:
        current_plan = _get_plan(db, plan_id)
        if "_binding" in current_plan:
            raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
        _, run_record = _human_trigger(db, current_plan, "run-now", dict(requestId=req_id, expectedRevision=target_rev), sv=sv)
    return dict(
        ok=True,
        plan=_plan_summary(W.registry(), current_plan),
        run=dict(
            id=run_record.get("id"),
            state=run_record.get("state"),
            dispatchState=run_record.get("dispatchState"),
            source=run_record.get("source"),
            triggeredAt=run_record.get("triggeredAt"),
            reasonCode=run_record.get("reasonCode"),
            reason=run_record.get("reason"),
        ),
        approvalRef=grant_id,
        notice="已加入立即运行队列，本机调度器将自动派发到该计划的专属会话；稍后可调用 list_scheduled_tasks(plan_id=...) 查看运行状态。",
    )


def _agent_toggle(ident, args, validate_live):
    from .evidence_redaction import redact

    allowed = {"plan_id", "enabled", "expected_revision"}
    if not isinstance(args, dict) or not {"plan_id", "enabled"} <= args.keys() or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "toggle_scheduled_task 需要 plan_id 和 enabled，可选 expected_revision")
    plan_id = args.get("plan_id")
    enabled = args.get("enabled")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise W.Problem("invalid_arguments", "plan_id 必须是非空字符串")
    if type(enabled) is not bool:
        raise W.Problem("invalid_arguments", "enabled 必须是布尔值")
    plan_id = plan_id.strip()
    explicit_rev = args.get("expected_revision")
    if explicit_rev is not None and type(explicit_rev) is not int:
        raise W.Problem("invalid_arguments", "expected_revision 必须是整数")

    validate_live()
    data, _ = _validate_agent_caller(ident)
    with _database() as db:
        plan = _get_plan(db, plan_id)
    if "_binding" in plan:
        raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
    if explicit_rev is not None and explicit_rev != plan["revision"]:
        raise W.Problem("schedule_changed", "计划版本已变化，请重新读取", 409)
    if plan["enabled"] == enabled:
        return dict(
            ok=True,
            alreadyInState=True,
            plan=_plan_summary(data, plan),
            notice="该定时任务已经处于目标状态，无需重复修改。",
        )
    if enabled and plan["timing"].get("frequency") != "event" and _next_time(plan["timing"], time.time()) is None:
        raise W.Problem("invalid_schedule_time", "单次计划已过，修改时间后才能启用")

    target_rev = plan["revision"]
    target_label, target_path = _target_display(data, plan.get("target") or {})
    action_payload = dict(
        kind="scheduled-task-toggle",
        tool="toggle_scheduled_task",
        planId=plan["id"],
        revision=target_rev,
        title=redact(plan["title"]),
        enabled=enabled,
        timingSummary=_format_timing_summary(plan["timing"]),
        targetLabel=redact(target_label),
        targetPath=target_path,
        modelProfileId=plan.get("modelProfileId"),
        modelLabel=redact(_model_display(plan.get("model"), include_effective_main=True)),
        authority=dict(
            mode=(plan.get("authority") or {}).get("mode"),
            write=bool((plan.get("authority") or {}).get("write")),
            execute=bool((plan.get("authority") or {}).get("execute")),
        ),
    )

    def live_check():
        validate_live()
        _validate_agent_caller(ident)
        with _database() as db:
            current_plan = _get_plan(db, plan_id)
        if "_binding" in current_plan or current_plan["revision"] != target_rev:
            raise W.Problem("schedule_changed", "计划在等待批准期间发生变化，请重新读取后确认", 409)

    grant_id = permissions.authorize(action_payload, human_only=True, validate_live=live_check)

    live_check()
    with _database(write=True) as db:
        current_plan = _get_plan(db, plan_id)
        if "_binding" in current_plan:
            raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请稍后再试", 409)
        updated = _set_enabled(db, current_plan, dict(enabled=enabled, expectedRevision=target_rev))
    return dict(
        ok=True,
        plan=_plan_summary(W.registry(), updated),
        approvalRef=grant_id,
        notice="定时任务已启用。" if enabled else "定时任务已暂停。",
    )


def _agent_delete(ident, args, sv, validate_live):
    from .evidence_redaction import redact

    allowed = {"plan_id", "delete_conversation", "expected_revision"}
    if not isinstance(args, dict) or "plan_id" not in args or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "delete_scheduled_task 需要 plan_id，可选 delete_conversation 和 expected_revision")
    plan_id = args.get("plan_id")
    if not isinstance(plan_id, str) or not plan_id.strip():
        raise W.Problem("invalid_arguments", "plan_id 必须是非空字符串")
    plan_id = plan_id.strip()
    delete_conversation = args.get("delete_conversation", True)
    if type(delete_conversation) is not bool:
        raise W.Problem("invalid_arguments", "delete_conversation 必须是布尔值")
    explicit_rev = args.get("expected_revision")
    if explicit_rev is not None and type(explicit_rev) is not int:
        raise W.Problem("invalid_arguments", "expected_revision 必须是整数")

    validate_live()
    data, _ = _validate_agent_caller(ident)
    with _database() as db:
        plan = _get_plan(db, plan_id)
        if explicit_rev is not None and explicit_rev != plan["revision"]:
            raise W.Problem("schedule_changed", "计划版本已变化，请重新读取", 409)
        _check_plan_not_active(db, plan, sv)

    target_rev = plan["revision"]
    target_label, target_path = _target_display(data, plan.get("target") or {})
    action_payload = dict(
        kind="scheduled-task-delete",
        tool="delete_scheduled_task",
        planId=plan["id"],
        revision=target_rev,
        title=redact(plan["title"]),
        enabled=bool(plan.get("enabled")),
        deleteConversation=delete_conversation,
        conversationId=plan.get("conversationId"),
        timingSummary=_format_timing_summary(plan["timing"]),
        targetLabel=redact(target_label),
        targetPath=target_path,
        modelProfileId=plan.get("modelProfileId"),
        modelLabel=redact(_model_display(plan.get("model"), include_effective_main=True)),
        authority=dict(
            mode=(plan.get("authority") or {}).get("mode"),
            write=bool((plan.get("authority") or {}).get("write")),
            execute=bool((plan.get("authority") or {}).get("execute")),
        ),
    )

    def live_check():
        validate_live()
        _validate_agent_caller(ident)
        with _database() as db:
            current_plan = _get_plan(db, plan_id)
            if current_plan["revision"] != target_rev:
                raise W.Problem("schedule_changed", "计划在等待批准期间发生变化，请重新读取后确认", 409)
            _check_plan_not_active(db, current_plan, sv)

    grant_id = permissions.authorize(action_payload, human_only=True, validate_live=live_check)

    overrides = permissions.request_overrides(grant_id)
    final_delete_conv = delete_conversation
    if "deleteConversation" in overrides and type(overrides["deleteConversation"]) is bool:
        final_delete_conv = overrides["deleteConversation"]

    live_check()
    result = _delete_plan(
        plan_id,
        dict(confirm=True, expectedRevision=target_rev, deleteConversation=final_delete_conv),
        sv,
    )
    return dict(
        ok=True,
        deletedPlanId=result["deleted"],
        title=result["title"],
        conversationId=result["conversationId"],
        conversationDeleted=result["conversationDeleted"],
        conversationCleanupError=result["conversationCleanupError"],
        approvalRef=grant_id,
        notice=(
            "定时任务及关联定时会话已永久删除。"
            if result["conversationDeleted"]
            else (
                f"定时任务已删除；关联会话未能立即清理（{result['conversationCleanupError']}），可在已归档列表重试删除。"
                if result["conversationCleanupError"]
                else "定时任务已删除，原关联会话已解除绑定并保留为普通历史会话。"
            )
        ),
    )


def agent_invoke(ident, operation, args, sv, validate_live):
    """Host-side RPC dispatcher for model-callable scheduled-task tools."""
    try:
        if operation == "schedule-list":
            return _agent_list(ident, args)
        if operation == "schedule-create":
            if sv is None:
                raise W.Problem("host_required", "创建定时任务需要运行中的宿主", 503)
            return _agent_create(ident, args, sv, validate_live)
        if operation == "schedule-run-now":
            return _agent_run_now(ident, args, validate_live, sv=sv)
        if operation == "schedule-toggle":
            return _agent_toggle(ident, args, validate_live)
        if operation == "schedule-delete":
            return _agent_delete(ident, args, sv, validate_live)
    except sqlite3.Error as error:
        raise W.Problem("schedule_storage_unavailable", "定时任务存储暂不可用，原记录已保留", 503) from error
    raise W.Problem("invalid_agent_call", "不支持的定时任务操作", 403)
