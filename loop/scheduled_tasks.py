"""Local calendar plans and durable dispatch history for the desktop host."""

from contextlib import contextmanager
from datetime import date, datetime, time as wall_time, timedelta, timezone
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import operations, permissions, runtime as RT, scheduled_execution, workbench as W
from .filelock import FileLock

IN_FLIGHT_SQL = "('queued','dispatching','running','waiting','unknown')"
POLL_SECONDS = 0.5
DISPATCH_GRACE_SECONDS = 8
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
    frequency, clock, zone = (raw.get(key) for key in ("frequency", "time", "timezone"))
    if (frequency not in ("once", "daily", "weekly") or not isinstance(clock, str)
            or not re.fullmatch(r"\d{2}:\d{2}(?::\d{2})?", clock)):
        raise W.Problem("invalid_schedule", "请选择单次、每日或每周并填写有效时间")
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


def _complete_binding(plan, sv):
    scheduled_execution.materialize(plan, sv)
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


def _configure(db, body, previous=None):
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
    if previous and previous["target"]["projectId"] != target["projectId"]:
        raise W.Problem("schedule_project_changed", "计划的项目归属固定，请在原项目内选择目录", 409)
    if previous and target.get("checkoutConversationId") and target["checkoutConversationId"] == previous.get("conversationId"):
        raise W.Problem("invalid_schedule_target", "请选择实际持有工作树的会话")
    now = time.time()
    next_run = _next_time(timing, now)
    same_timing = previous and timing == previous["timing"]
    if next_run is None and not same_timing:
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
    if enabled and next_run is None:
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


def _check_plan_not_active(db, plan):
    busy = db.execute(
        f"SELECT id FROM runs WHERE plan_id=? AND state IN {IN_FLIGHT_SQL} LIMIT 1",
        (plan["id"],),
    ).fetchone()
    if busy:
        raise W.Problem("schedule_active_run", "该定时任务仍有运行中或待派发的任务，请先停止后再删除", 409)
    conv_id = plan.get("conversationId")
    if conv_id:
        run_dir = W.P.data_root() / "runs" / conv_id
        if run_dir.is_dir() and RT.status(run_dir)["active"]:
            raise W.Problem("schedule_active_run", "关联定时会话仍在运行，请先停止后再删除", 409)


def _delete_plan(plan_id, body, sv=None):
    body = body if isinstance(body, dict) else {}
    if body.get("confirm") is not True:
        raise W.Problem("confirmation", "请确认删除定时任务计划")
    delete_conversation = body.get("deleteConversation", True)
    if type(delete_conversation) is not bool:
        raise W.Problem("invalid_schedule", "deleteConversation 必须是布尔值")

    with _database(write=True) as db:
        plan = _get_plan(db, plan_id)
        if "expectedRevision" in body and body.get("expectedRevision") is not None:
            _expected(plan, body)
        _check_plan_not_active(db, plan)
        conv_id = plan.get("conversationId")
        title = plan.get("title") or ""
        db.execute("DELETE FROM runs WHERE plan_id=?", (plan["id"],))
        db.execute("DELETE FROM plans WHERE id=?", (plan["id"],))

    conversation_deleted = False
    conversation_cleanup_error = None
    if conv_id:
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


def _run(db, plan_id, run_id):
    record = db.execute("SELECT data FROM runs WHERE plan_id=? AND id=?", (plan_id, run_id)).fetchone()
    if not record:
        raise W.Problem("schedule_run_not_found", "运行记录不存在", 404)
    return json.loads(record[0])


def _by_trigger(db, plan_id, key):
    record = db.execute("SELECT data FROM runs WHERE plan_id=? AND trigger_key=?", (plan_id, key)).fetchone()
    return json.loads(record[0]) if record else None


def _new_run(db, plan, key, source, *, scheduled_at=None, missed_id=None, missed=False):
    existing = _by_trigger(db, plan["id"], key)
    if existing is not None:
        return existing
    busy = db.execute(f"SELECT id FROM runs WHERE plan_id=? AND state IN {IN_FLIGHT_SQL} LIMIT 1",
                      (plan["id"],)).fetchone()
    now = time.time()
    record = dict(
        id=uuid.uuid4().hex, planId=plan["id"], planRevision=plan["revision"], plan=plan,
        source=source, scheduledAt=scheduled_at, missedRunId=missed_id, triggeredAt=now,
        startedAt=None, endedAt=None, conversationId=None, runId=None, activeRunId=None,
        dispatchReceiptId=None, dispatchState="queued", state="queued", reasonCode=None, reason=None,
        execution=None,
    )
    if missed:
        record.update(state="missed", dispatchState="not_dispatched", endedAt=now,
                      reasonCode="service_unavailable", reason="到点时本地服务未及时运行，等待手动补跑")
    elif busy:
        record.update(state="skipped", dispatchState="not_dispatched", endedAt=now,
                      reasonCode="overlap", reason="同一计划已有在途或待核对的运行",
                      blockingRunId=busy[0])
    db.execute("INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
               (record["id"], plan["id"], key, record["state"], json.dumps(record, ensure_ascii=False)))
    return record


def _history(db, plan_id, query):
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
    return dict(runs=[json.loads(row["data"]) for row in rows[:count]],
                nextCursor=f"{plan_id}:{rows[count - 1]['seq']}" if len(rows) > count else None)


def _human_trigger(db, plan, action, body):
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
        return 202, _new_run(db, plan, key, source)
    latest = db.execute("""SELECT data FROM runs WHERE plan_id=? AND state='missed'
                        ORDER BY json_extract(data,'$.scheduledAt') DESC, seq DESC LIMIT 1""",
                        (plan["id"],)).fetchone()
    original = json.loads(latest[0]) if latest else None
    if not original or original["id"] != request_id:
        raise W.Problem("missed_changed", "只可补跑此计划最近一次错过，请刷新历史", 409)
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


def _execution_state(record, sv, handle):
    directory = sv._resolve_sid(record["conversationId"])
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
                return dict(state="completed", reasonCode=None, reason=None)
            if observed in ("error", "stuck", "budget"):
                return dict(state="failed", reasonCode="run_failed", reason="原运行的终态记录为失败")
            return _unknown("schedule_run_changed", "会话已进入其他运行，原轮未确认收尾")
    if runtime["active"]:
        if permissions.waiting_for_run(run_id):
            return dict(activeRunId=run_id, state="waiting", reasonCode="approval_required", reason="请在关联会话审批")
        return dict(activeRunId=run_id, state="running", reasonCode=None, reason=None)
    outcome = checkpoint.get("status") if checkpoint.get("run_id") == run_id else None
    if outcome not in ("success", "needs_human", "paused", "error", "stuck", "budget"):
        outcome = runtime.get("outcome")
        if not outcome and handle is not None and RT.confirm_owned_exit(directory, run_id, handle):
            runtime = RT.read(directory)
            outcome = runtime.get("outcome")
    end = runtime.get("finished_at")
    if outcome == "success":
        return dict(activeRunId=run_id, state="completed", endedAt=end, reasonCode=None, reason=None)
    if outcome in ("needs_human", "paused"):
        stopped = bool(record.get("stopRequestedAt"))
        return dict(activeRunId=run_id, state="stopped" if stopped else "waiting",
                    endedAt=end if stopped else None,
                    reasonCode="user_stopped" if stopped else "response_required",
                    reason="用户已停止本次运行" if stopped else "请在关联会话继续")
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


class Scheduler:
    def __init__(self, sv):
        self.sv = sv
        self.started_at = time.time()
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self._serve, name="local-scheduled-tasks", daemon=True)
        self.handles = {}

    def start(self):
        self.worker.start()

    def stop(self):
        self.stopping.set()

    def close(self):
        self.stop()
        self.worker.join(timeout=2)

    def _save(self, original, **changes):
        if not changes or all(original.get(k) == v for k, v in changes.items()):
            return
        with _database(write=True) as db:
            current = _run(db, original["planId"], original["id"])
            if current == original:
                _put_run(db, current, **changes)

    def _observe(self, recover):
        states = ("dispatching", "running", "waiting", "unknown") if recover else ("dispatching", "running", "waiting")
        with _database() as db:
            rows = db.execute("SELECT data FROM runs WHERE state IN (" + ",".join("?" for _ in states) + ")",
                              states).fetchall()
        for (raw,) in rows:
            record = json.loads(raw)
            if record["dispatchState"] in ("sending", "unknown"):
                receipt = operations.get(W.P.data_root(), record["dispatchReceiptId"])
                response = (receipt or {}).get("response") or {}
                if (response.get("scheduledRunId") != record["id"]
                        or response.get("conversationId") != record["conversationId"]):
                    self._save(record, dispatchState="unknown", **_unknown(
                        "schedule_dispatch_unknown", "原分派结果未确认，保留记录待核对"))
                elif receipt["state"] == "completed" and response.get("runId"):
                    self._save(record, dispatchState="accepted", state="running", runId=response["runId"],
                               activeRunId=response["runId"], startedAt=response.get("startedAt"),
                               reasonCode=None, reason=None)
                elif receipt["state"] == "failed":
                    self._save(record, **_rejected(response["code"], response["error"]))
                continue
            handle = self.handles.get(record["id"])
            result = _execution_state(record, self.sv, handle)
            self._save(record, **result)
        # A run can publish its terminal checkpoint before its process exits.
        self.handles = {ident: handle for ident, handle in self.handles.items() if handle.poll() is None}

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
                    _new_run(db, plan, key, "scheduled", scheduled_at=due, missed=due < before)
                _save_plan(db, dict(plan, nextRunAt=next_run))

    def _take(self):
        with _database(write=True) as db:
            row = db.execute("SELECT data FROM runs WHERE state='queued' ORDER BY seq LIMIT 1").fetchone()
            if not row:
                return None
            record = json.loads(row[0])
            if record["source"] == "scheduled" and record["scheduledAt"] < self.started_at:
                _put_run(db, record, state="missed", dispatchState="not_dispatched", endedAt=time.time(),
                         reasonCode="service_unavailable", reason="服务重启前到期，原记录尚未分派")
                return None
            return _put_run(db, record, state="dispatching", dispatchState="sending",
                            dispatchReceiptId="schedule_" + record["id"])

    def _dispatch(self, record):
        with _database() as db:
            current = _get_plan(db, record["planId"])
        if any(record["plan"][key] != current[key] for key in ("target", "authority")):
            self._save(record, **_rejected("schedule_authority_changed", "计划授权或目标已修改，请重新触发"))
            return
        try:
            if not current.get("conversationId"):
                with _database(write=True) as db:
                    current = _save_plan(db, scheduled_execution.reserve(current))
            if "_binding" in current:
                current = _complete_binding(current, self.sv)
            ident, route, body, execution = scheduled_execution.prepare(record, current["conversationId"], self.sv)
        except W.Problem as error:
            self._save(record, **_rejected(error.code, error.message))
            return
        self._save(record, conversationId=ident, execution=execution)
        record = dict(record, conversationId=ident, execution=execution)
        request_id = record["dispatchReceiptId"]
        root = W.P.data_root()
        fresh, _ = operations.claim(root, request_id, route, body)
        if not fresh:
            return
        try:
            status, response = W.conversation_route(
                "POST", ["conversations", "threads", ident, "send"], {},
                dict(body, _request_id=request_id), self.sv, scheduled_start=True)
        except W.Problem as error:
            status, response = error.status, dict(code=error.code, error=error.message)
        bound = dict(scheduledRunId=record["id"], conversationId=ident)
        if status >= 400:
            code = response.get("code", "schedule_launch_rejected")
            reason = response.get("error", "默认 L0 发送被拒绝")
            operations.finish(root, request_id, status, dict(bound, code=code, error=reason))
            self._save(record, **_rejected(code, reason))
            return
        directory = self.sv._resolve_sid(ident)
        runtime = RT.read(directory) if directory else {}
        if not runtime.get("run_id") or not response.get("pid") or runtime.get("pid") != response["pid"]:
            operations.finish(root, request_id, 202, bound, state="unknown")
            self._save(record, dispatchState="unknown", **_unknown(
                "schedule_dispatch_unknown", "分派回执与实际运行身份无法核对"))
            return
        run_id = runtime["run_id"]
        started = runtime.get("started_at")
        operations.finish(root, request_id, 200, dict(bound, runId=run_id, startedAt=started))
        handle = self.sv.PROCS.get(ident)
        if handle is not None:
            self.handles[record["id"]] = handle
        self._save(record, state="running", dispatchState="accepted", runId=run_id, activeRunId=run_id,
                   startedAt=started, reasonCode=None, reason=None)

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


def route(method, parts, query, body, sv):
    try:
        if method == "POST" and not parts:
            with _database(write=True) as db:
                reservation = _configure(db, body)
            return 201, _complete_binding(reservation, sv)
        if method == "POST" and len(parts) == 2 and parts[1] == "delete":
            return 200, _delete_plan(parts[0], body, sv)
        with _database(method == "POST") as db:
            if not parts:
                return 200, dict(plans=[_plan_view(_plan(row)) for row in db.execute("SELECT * FROM plans ORDER BY rowid DESC")])
            plan = _get_plan(db, parts[0])
            if method == "POST" and "_binding" in plan:
                raise W.Problem("schedule_binding_pending", "定时会话正在恢复，请刷新后再试", 409)
            tail = parts[1:]
            if not tail:
                return (200, _plan_view(plan)) if method == "GET" else (200, _configure(db, body, plan))
            if method == "POST" and tail == ["enabled"]:
                return 200, _set_enabled(db, plan, body)
            if method == "POST" and tail in (["run-now"], ["catch-up"]):
                return _human_trigger(db, plan, tail[0], body)
            if method == "GET" and tail == ["runs"]:
                return 200, _history(db, plan["id"], query)
            if method == "GET" and len(tail) == 2 and tail[0] == "runs":
                return 200, _run(db, plan["id"], tail[1])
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
    if not pid:
        return "普通会话（独立定时工作目录）", target.get("path") if isinstance(target, dict) else None
    proj = (data.get("projects") or {}).get(pid)
    pname = str(proj.get("name") or pid) if isinstance(proj, dict) else str(pid)
    branch = target.get("branch") if isinstance(target, dict) else None
    label = f"{pname}（工作树 {branch}）" if branch else pname
    return label, target.get("path") if isinstance(target, dict) else None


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
            projectId=(view.get("target") or {}).get("projectId"),
            label=target_label,
            path=target_path,
            branch=(view.get("target") or {}).get("branch"),
        ),
        authority=dict(
            mode=(view.get("authority") or {}).get("mode"),
            write=bool((view.get("authority") or {}).get("write")),
            execute=bool((view.get("authority") or {}).get("execute")),
        ),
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
            dict(
                id=p["id"],
                name=p.get("name") or p.get("model") or p["id"],
                model=p.get("model") or "",
                providerName=p.get("provider_name") or "",
                isDefaultMain=(p["id"] == main_pid),
            )
            for p in (pub.get("profiles") or [])
            if p.get("id") and p.get("model") and p.get("has_key")
        ]
    except Exception:
        available_models = []
    with _database() as db:
        plans = [_plan(row) for row in db.execute("SELECT * FROM plans ORDER BY rowid DESC")]
        selected = None
        runs = None
        if plan_id is not None:
            selected = _get_plan(db, plan_id.strip())
            runs = _history(db, selected["id"], {"limit": [str(runs_limit)]})["runs"]
    result = dict(
        ok=True,
        localTimezone=local_tz,
        nowIso=now_iso,
        defaultPermissionMode=default_prof["mode"],
        availableModels=available_models,
        plans=[_plan_summary(data, p) for p in plans],
    )
    if selected is not None:
        result["selectedPlan"] = _plan_summary(data, selected)
        result["runs"] = [
            dict(
                id=r.get("id"),
                state=r.get("state"),
                dispatchState=r.get("dispatchState"),
                source=r.get("source"),
                scheduledAt=r.get("scheduledAt"),
                triggeredAt=r.get("triggeredAt"),
                startedAt=r.get("startedAt"),
                endedAt=r.get("endedAt"),
                conversationId=r.get("conversationId"),
                runId=r.get("runId"),
                reasonCode=r.get("reasonCode"),
                reason=r.get("reason"),
            )
            for r in (runs or [])
        ]
    return result


def _agent_create(ident, args, sv, validate_live):
    from . import agent_gateway
    from .evidence_redaction import redact
    from .tools import current_call

    allowed = {
        "title", "instructions", "frequency", "time", "date", "weekday", "timezone",
        "enabled", "target_scope", "project_id", "use_current_worktree",
        "mode", "write", "execute", "model_profile_id",
    }
    if not isinstance(args, dict) or not {"title", "instructions", "frequency", "time"} <= args.keys() or (args.keys() - allowed):
        raise W.Problem("invalid_arguments", "create_scheduled_task 需要 title、instructions、frequency、time，可选 date/weekday/timezone/enabled/target_scope/project_id/use_current_worktree/mode/write/execute/model_profile_id")
    validate_live()
    data, thread = _validate_agent_caller(ident)
    title = args.get("title")
    instructions = args.get("instructions")
    if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 100
            or not isinstance(instructions, str) or not 1 <= len(instructions.strip()) <= 20000
            or "\0" in title or "\0" in instructions):
        raise W.Problem("invalid_schedule", "请填写 1~100 字计划标题与 1~20000 字任务说明")
    enabled = args.get("enabled", True)
    if type(enabled) is not bool:
        raise W.Problem("invalid_schedule", "enabled 必须是布尔值")

    raw_timing = dict(
        frequency=args.get("frequency"),
        time=args.get("time"),
        timezone=args.get("timezone") or _default_local_timezone(),
    )
    if "date" in args and args["date"] is not None:
        raw_timing["date"] = args["date"]
    if "weekday" in args and args["weekday"] is not None:
        raw_timing["weekday"] = args["weekday"]
    timing = _timing(raw_timing)
    if _next_time(timing, time.time()) is None:
        raise W.Problem("invalid_schedule_time", "请选择未来且在指定时区存在的单次时间")

    target_selection = _resolve_agent_target(data, ident, thread, args)
    default_prof = permissions.default_profile()
    expected_perm_rev = default_prof["revision"]
    mode = args.get("mode", default_prof["mode"])
    write_flag = args.get("write", False)
    exec_flag = args.get("execute", False)
    authority_req = dict(mode=mode, expectedRevision=expected_perm_rev, write=write_flag, execute=exec_flag)

    # 审批弹窗前先走一遍 confirm_plan 与模型档案校验，拦截超权或失效目录/模型，避免弹出注定失败的审批卡。
    preview_target, preview_ceiling = scheduled_execution.confirm_plan(target_selection, authority_req, confirmed=True)
    model_pid, model_summary = _resolve_agent_model_profile(args.get("model_profile_id"))
    target_label, target_path = _target_display(data, preview_target)

    action_payload = dict(
        kind="scheduled-task-create",
        tool="create_scheduled_task",
        title=redact(title.strip()),
        enabled=enabled,
        timing=timing,
        timingSummary=_format_timing_summary(timing),
        targetLabel=redact(target_label),
        targetPath=target_path,
        modelProfileId=model_pid,
        modelLabel=redact(_model_display(model_summary, include_effective_main=True)),
        authority=dict(mode=preview_ceiling["mode"], write=preview_ceiling["write"], execute=preview_ceiling["execute"]),
        instructionsPreview=redact(instructions.strip()[:500]),
    )

    def live_check():
        validate_live()
        _validate_agent_caller(ident)
        if permissions.default_profile()["revision"] != expected_perm_rev:
            raise W.Problem("permission_changed", "当前权限已变化，请重新核对定时计划", 409)
        if model_pid:
            scheduled_execution.confirm_model(model_pid)

    grant_id = permissions.authorize(action_payload, human_only=True, validate_live=live_check)

    # 拿到用户亲自批准后再落库并物化专属定时会话；若用户在审核卡上改选了任务模型，以用户选择为准。
    live_check()
    overrides = permissions.request_overrides(grant_id)
    effective_model_pid = overrides["modelProfileId"] if "modelProfileId" in overrides else model_pid
    call = current_call() or {}
    req_id = agent_gateway.request_id(call) if {"sessionId", "runId", "actionId"} <= call.keys() else None
    body = dict(
        title=title.strip(),
        instructions=instructions.strip(),
        timing=timing,
        enabled=enabled,
        target=target_selection,
        authority=authority_req,
        modelProfileId=effective_model_pid,
        confirm=True,
    )
    if req_id:
        body["_request_id"] = req_id
    with _database(write=True) as db:
        reservation = _configure(db, body)
    ready = _complete_binding(reservation, sv)
    latest_data = W.registry()
    return dict(
        ok=True,
        plan=_plan_summary(latest_data, ready),
        approvalRef=grant_id,
        notice="定时任务已创建并绑定专属会话；可前往左侧「定时任务」查看，或经审批调用 run_scheduled_task_now 立即试跑。",
    )


def _agent_run_now(ident, args, validate_live):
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
        _, run_record = _human_trigger(db, current_plan, "run-now", dict(requestId=req_id, expectedRevision=target_rev))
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
    if enabled and _next_time(plan["timing"], time.time()) is None:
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
        _check_plan_not_active(db, plan)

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
            _check_plan_not_active(db, current_plan)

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
            return _agent_run_now(ident, args, validate_live)
        if operation == "schedule-toggle":
            return _agent_toggle(ident, args, validate_live)
        if operation == "schedule-delete":
            return _agent_delete(ident, args, sv, validate_live)
    except sqlite3.Error as error:
        raise W.Problem("schedule_storage_unavailable", "定时任务存储暂不可用，原记录已保留", 503) from error
    raise W.Problem("invalid_agent_call", "不支持的定时任务操作", 403)
