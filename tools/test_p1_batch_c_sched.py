"""Batch C (P1-14 & P1-15) scheduled tasks tests: broadcast re-verification, cross-process dispatch reconciliation, real two-process tests, and P0-04/05 integration."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (
    agent_gateway,
    operations,
    permissions,
    runtime as RT,
    scheduled_tasks,
    workbench,
)
from loop.filelock import FileLock
from tools.test_conversations import ConversationFixture


SCHED_BASE = "/api/v2/scheduled-tasks"
EVENTS_TRIGGER = "/api/v2/events/trigger"


def _clean_subprocess_env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("HARNESS_", "MODOT_"))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    env.update(overrides)
    return env


def _wait_ready_file(ready_path: Path, proc: subprocess.Popen, timeout: float = 25.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise AssertionError(
                f"server exited early rc={proc.returncode}\nstdout={out}\nstderr={err}"
            )
        if ready_path.is_file():
            raw = ready_path.read_text(encoding="utf-8")
            if raw.strip():
                return json.loads(raw)
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for ready file: {ready_path.name}")


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-Harness-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw}
        return int(err.code), payload


def _stop_proc(proc: subprocess.Popen) -> None:
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class _ControllableHandle:
    """Fake process handle whose exit status can be toggled across threads."""

    def __init__(self, exit_code=None, *, pid=None):
        self.exit_code = exit_code
        self.pid = pid if pid is not None else os.getpid()
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class _BlockingHandle:
    """Fake process handle whose poll() synchronizes with another thread via events."""

    def __init__(self, entered: threading.Event, release: threading.Event, *, exit_code=None):
        self.entered = entered
        self.release = release
        self.exit_code = exit_code

    def poll(self):
        self.entered.set()
        self.release.wait(timeout=5.0)
        return self.exit_code


class _FakeLocalOpenAIServer:
    """Local OpenAI-compatible shim for end-to-end headless server tests (zero external calls)."""

    def __init__(self):
        self.request_seen = threading.Event()
        self.release_reply = threading.Event()
        self.call_count = 0
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    payload = {}
                with parent._lock:
                    parent.call_count += 1
                    idx = parent.call_count
                parent.request_seen.set()
                parent.release_reply.wait(timeout=20.0)
                text = f"Local scheduled execution #{idx} completed."
                if payload.get("stream"):
                    body = (
                        "data: "
                        + json.dumps({
                            "id": f"chatcmpl-local-{idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}],
                        })
                        + "\n\n"
                        + "data: "
                        + json.dumps({
                            "id": f"chatcmpl-local-{idx}",
                            "object": "chat.completion.chunk",
                            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                        })
                        + "\n\n"
                        + "data: [DONE]\n\n"
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = json.dumps({
                        "id": f"chatcmpl-local-{idx}",
                        "object": "chat.completion",
                        "choices": [{
                            "index": 0,
                            "message": {"role": "assistant", "content": text},
                            "finish_reason": "stop",
                        }],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}/v1"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="fake-openai-shim")
        self.thread.start()

    def close(self):
        self.release_reply.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3.0)


class BatchCScheduledTasksTests(ConversationFixture, unittest.TestCase):
    def sched(self, method, path="", body=None, query=None):
        return workbench.handle(method, SCHED_BASE + path, query or {}, body or {}, self.sv)

    def create_plan(self, **overrides):
        prof = permissions.default_profile()
        body = {
            "title": "Batch C 事件计划",
            "instructions": "执行本地检查并输出摘要",
            "timing": {"frequency": "event", "eventTopic": "job.done"},
            "target": {"projectId": None},
            "authority": {"mode": prof["mode"], "expectedRevision": prof["revision"]},
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.sched("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def _insert_run(self, plan, **fields):
        record = dict(
            id="run" + os.urandom(14).hex(),
            planId=plan["id"],
            planRevision=plan["revision"],
            plan=plan,
            source="event",
            scheduledAt=None,
            missedRunId=None,
            triggeredAt=time.time() - 30,
            startedAt=time.time() - 29,
            endedAt=None,
            conversationId=plan["conversationId"],
            runId="native-seed-1",
            activeRunId="native-seed-1",
            dispatchReceiptId="schedule_seed",
            dispatchState="accepted",
            state="waiting",
            reasonCode="response_required",
            reason="请在关联会话继续",
            execution=None,
        )
        record.update(fields)
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
                (
                    record["id"],
                    plan["id"],
                    "seed:" + record["id"],
                    record["state"],
                    json.dumps(record, ensure_ascii=False),
                ),
            )
        return record

    def _write_exited_runtime(
        self,
        directory,
        *,
        run_id,
        state="completed",
        outcome="success",
        checkpoint_status="success",
        task_id=None,
    ):
        directory = Path(directory)
        rt_data = {
            "run_id": run_id,
            "pid": 99999999,
            "identity": "dead-proc-id",
            "phase": "finished",
            "state": state,
            "outcome": outcome,
            "started_at": time.time() - 30,
            "finished_at": time.time() - 5,
        }
        (directory / "runtime.json").write_text(json.dumps(rt_data), encoding="utf-8")
        session_data = {
            "run_id": run_id,
            "status": checkpoint_status,
            "taskInput": {"id": task_id or run_id},
        }
        (directory / "session.json").write_text(json.dumps(session_data), encoding="utf-8")

    def _observe_in_separate_context(self, scheduler, *, recover=False):
        """Run Scheduler._observe with a separate in-process _ACTIVE_DISPATCH_RUN_IDS set (without mutating B's set)."""
        separate_set = set()
        with patch.object(scheduled_tasks, "_ACTIVE_DISPATCH_RUN_IDS", separate_set):
            scheduler._observe(recover)

    def _wait_until(self, predicate, *, timeout=10.0, interval=0.05):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    # ═══════════════════════════════════════════════════════════════════════
    # P1-14: Broadcast eligibility re-verification inside enqueue write tx
    # ═══════════════════════════════════════════════════════════════════════

    def test_p1_14_broadcast_rechecks_paused_plan_and_preserves_old_waiting_while_a_and_c_run(self):
        """P1-14: Pausing B via real route after candidate selection skips B, keeps old waiting untouched, runs A & C once, dedups replay, and resumes on re-enable."""
        plan_a = self.create_plan(title="P1-14 Plan A")
        plan_b = self.create_plan(title="P1-14 Plan B")
        plan_c = self.create_plan(title="P1-14 Plan C")

        # Control check: without pausing, all 3 enabled plans match and launch.
        ctrl_launched = []
        self.sv.PROCS = {}

        def ctrl_launch(directory, text, **options):
            RT.register(directory, os.getpid())
            ctrl_launched.append(directory.name)
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=ctrl_launch):
            c_ctrl, r_ctrl = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "job.done", "eventId": "evt-p1-14-ctrl"},
                self.sv,
            )
        self.assertEqual(c_ctrl, 200, r_ctrl)
        self.assertEqual(len(ctrl_launched), 3)
        self.assertEqual(
            {d["targetId"] for d in r_ctrl["dispatched"] if d["state"] == "running"},
            {plan_a["id"], plan_b["id"], plan_c["id"]},
        )

        # Settle A, B, C back to idle, then seed an old exited waiting run on B.
        for p in (plan_a, plan_b, plan_c):
            cdir = self.sv._resolve_sid(p["conversationId"])
            self._write_exited_runtime(cdir, run_id="ctrl-done-" + p["id"][:6])
            with scheduled_tasks._database(write=True) as db:
                scheduled_tasks._settle_runs(db, p["id"], ("running",), reason_code="done", reason="done")

        b_dir = self.sv._resolve_sid(plan_b["conversationId"])
        self._write_exited_runtime(
            b_dir,
            run_id="old-wait-b",
            state="waiting_approval",
            outcome="needs_human",
            checkpoint_status="needs_human",
        )
        old_wait_b = self._insert_run(
            plan_b,
            runId="old-wait-b",
            activeRunId="old-wait-b",
            state="waiting",
            reasonCode="response_required",
        )

        launched = []

        def race_launch(directory, text, **options):
            RT.register(directory, os.getpid())
            launched.append(directory.name)
            return 200, {"pid": os.getpid()}

        after_a = threading.Event()
        release_a = threading.Event()
        pause_outcome = {}
        orig_dispatch = scheduled_tasks._dispatch_event_to_plan

        def wrapped_dispatch(plan_id, **kwargs):
            res = orig_dispatch(plan_id, **kwargs)
            if plan_id == plan_a["id"]:
                after_a.set()
                self.assertTrue(release_a.wait(timeout=5.0), "pause thread timed out")
            return res

        def pause_b_real_route():
            try:
                self.assertTrue(after_a.wait(timeout=5.0))
                code_p, body_p = workbench.handle(
                    "POST",
                    f"{SCHED_BASE}/{plan_b['id']}/enabled",
                    {},
                    {"enabled": False, "expectedRevision": plan_b["revision"]},
                    self.sv,
                )
                _, db_b = self.sched("GET", f"/{plan_b['id']}")
                pause_outcome["code"] = code_p
                pause_outcome["reply_enabled"] = body_p.get("enabled")
                pause_outcome["db_enabled"] = db_b.get("enabled")
                pause_outcome["revision"] = db_b.get("revision")
            finally:
                release_a.set()

        t_pause = threading.Thread(target=pause_b_real_route, daemon=True)
        t_pause.start()
        with (
            patch.object(self.sv, "_continue", side_effect=race_launch),
            patch.object(scheduled_tasks, "_dispatch_event_to_plan", side_effect=wrapped_dispatch),
        ):
            code_bc, resp_bc = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "job.done", "eventId": "evt-p1-14"},
                self.sv,
            )
        t_pause.join(timeout=5.0)

        # Real route pause committed without outer workbench lock deadlock!
        self.assertEqual(pause_outcome.get("code"), 200, pause_outcome)
        self.assertIs(pause_outcome.get("reply_enabled"), False)
        self.assertIs(pause_outcome.get("db_enabled"), False)

        # Broadcast response: A and C each launched once; B skipped with no scheduledRunId/runId
        self.assertEqual(code_bc, 200, resp_bc)
        self.assertFalse(resp_bc["deduplicated"])
        by_target = {d["targetId"]: d for d in resp_bc["dispatched"]}
        self.assertEqual(by_target[plan_a["id"]]["state"], "running")
        self.assertEqual(by_target[plan_c["id"]]["state"], "running")
        self.assertEqual(by_target[plan_b["id"]]["state"], "skipped")
        self.assertEqual(by_target[plan_b["id"]]["reasonCode"], "plan_disabled")
        self.assertFalse(by_target[plan_b["id"]]["queued"])
        self.assertNotIn("scheduledRunId", by_target[plan_b["id"]])
        self.assertNotIn("runId", by_target[plan_b["id"]])

        self.assertEqual(launched, [plan_a["conversationId"], plan_c["conversationId"]])
        self.assertNotIn(plan_b["conversationId"], launched)

        # Plan B runs: NO new run created, old waiting run UNTOUCHED!
        _, b_runs_resp = self.sched("GET", f"/{plan_b['id']}/runs")
        b_runs = b_runs_resp["runs"]
        new_b_event_runs = [
            r for r in b_runs
            if (r.get("eventMeta") or {}).get("eventId") == "evt-p1-14"
        ]
        self.assertEqual(new_b_event_runs, [], b_runs)
        old_b_after = next(r for r in b_runs if r["id"] == old_wait_b["id"])
        self.assertEqual(old_b_after["state"], "waiting")
        self.assertEqual(old_b_after["reasonCode"], "response_required")

        # Replaying same eventId returns deduplicated=True and launches nothing
        with patch.object(self.sv, "_continue", side_effect=race_launch):
            c_dup, r_dup = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "job.done", "eventId": "evt-p1-14"},
                self.sv,
            )
        self.assertEqual(c_dup, 200, r_dup)
        self.assertTrue(r_dup["deduplicated"])
        self.assertEqual(r_dup["dispatched"], resp_bc["dispatched"])
        self.assertEqual(len(launched), 2)

        # Re-enable B and broadcast a NEW eventId -> B triggers normally!
        c_re, re_b = self.sched("POST", f"/{plan_b['id']}/enabled", {
            "enabled": True,
            "expectedRevision": pause_outcome["revision"],
        })
        self.assertEqual(c_re, 200, re_b)
        self.assertTrue(re_b["enabled"])

        # Mark A & C idle so only clean behavior is observed
        for p in (plan_a, plan_c):
            self._write_exited_runtime(self.sv._resolve_sid(p["conversationId"]), run_id="race-done-" + p["id"][:6])
            with scheduled_tasks._database(write=True) as db:
                scheduled_tasks._settle_runs(db, p["id"], ("running",), reason_code="done", reason="done")

        launched_after_re = []
        with patch.object(
            self.sv,
            "_continue",
            side_effect=lambda d, t, **kw: (RT.register(d, os.getpid()), launched_after_re.append(d.name)) and (200, {"pid": os.getpid()}),
        ):
            c_new, r_new = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "job.done", "eventId": "evt-p1-14-after-reenable"},
                self.sv,
            )
        self.assertEqual(c_new, 200, r_new)
        self.assertIn(plan_b["conversationId"], launched_after_re)
        b_new_item = next(d for d in r_new["dispatched"] if d["targetId"] == plan_b["id"])
        self.assertEqual(b_new_item["state"], "running")

    def test_p1_14_broadcast_rechecks_topic_frequency_deleted_and_binding_pending(self):
        """P1-14: Mutating B's topic, frequency, deleting B, or pending binding mid-broadcast skips B while A & C execute once."""
        prof = permissions.default_profile()
        cases = ("topic_changed", "frequency_changed", "deleted", "binding_pending")
        expected_reason = {
            "topic_changed": "plan_topic_changed",
            "frequency_changed": "plan_frequency_changed",
            "deleted": "plan_deleted",
            "binding_pending": "schedule_binding_pending",
        }
        for idx, kind in enumerate(cases):
            with self.subTest(mutation=kind):
                topic = f"job.mut.{idx}"
                plan_a = self.create_plan(title=f"A-{kind}", timing={"frequency": "event", "eventTopic": topic})
                plan_b = self.create_plan(title=f"B-{kind}", timing={"frequency": "event", "eventTopic": topic})
                plan_c = self.create_plan(title=f"C-{kind}", timing={"frequency": "event", "eventTopic": topic})

                b_dir = self.sv._resolve_sid(plan_b["conversationId"])
                self._write_exited_runtime(b_dir, run_id=f"wait-{kind}", outcome="needs_human", checkpoint_status="needs_human")
                old_wait = self._insert_run(plan_b, runId=f"wait-{kind}", activeRunId=f"wait-{kind}", state="waiting")

                launched = []

                def launch_fn(directory, text, **options):
                    RT.register(directory, os.getpid())
                    launched.append(directory.name)
                    return 200, {"pid": os.getpid()}

                after_a = threading.Event()
                release_a = threading.Event()
                orig_dispatch = scheduled_tasks._dispatch_event_to_plan

                def wrapped(plan_id, **kwargs):
                    out = orig_dispatch(plan_id, **kwargs)
                    if plan_id == plan_a["id"]:
                        after_a.set()
                        self.assertTrue(release_a.wait(timeout=5.0))
                    return out

                def mutate_b():
                    try:
                        self.assertTrue(after_a.wait(timeout=5.0))
                        if kind == "topic_changed":
                            c, res = self.sched("POST", f"/{plan_b['id']}", {
                                "title": plan_b["title"],
                                "instructions": plan_b["instructions"],
                                "timing": {"frequency": "event", "eventTopic": "other.topic"},
                                "target": {"projectId": None},
                                "authority": {"mode": prof["mode"], "expectedRevision": prof["revision"]},
                                "expectedRevision": plan_b["revision"],
                                "confirm": True,
                            })
                            self.assertEqual(c, 200, res)
                        elif kind == "frequency_changed":
                            c, res = self.sched("POST", f"/{plan_b['id']}", {
                                "title": plan_b["title"],
                                "instructions": plan_b["instructions"],
                                "timing": {"frequency": "daily", "time": "09:30", "timezone": "UTC"},
                                "target": {"projectId": None},
                                "authority": {"mode": prof["mode"], "expectedRevision": prof["revision"]},
                                "expectedRevision": plan_b["revision"],
                                "confirm": True,
                            })
                            self.assertEqual(c, 200, res)
                        elif kind == "deleted":
                            c, res = self.sched("POST", f"/{plan_b['id']}/delete", {
                                "confirm": True,
                                "expectedRevision": plan_b["revision"],
                                "deleteConversation": False,
                            })
                            self.assertEqual(c, 200, res)
                        elif kind == "binding_pending":
                            with scheduled_tasks._database(write=True) as db:
                                cur = scheduled_tasks._get_plan(db, plan_b["id"])
                                cur["_binding"] = {"folder": None, "requestId": None}
                                scheduled_tasks._save_plan(db, cur)
                    finally:
                        release_a.set()

                t_mut = threading.Thread(target=mutate_b, daemon=True)
                t_mut.start()
                with (
                    patch.object(self.sv, "_continue", side_effect=launch_fn),
                    patch.object(scheduled_tasks, "_dispatch_event_to_plan", side_effect=wrapped),
                ):
                    code, resp = workbench.handle(
                        "POST", EVENTS_TRIGGER, {},
                        {"event": topic, "eventId": f"evt-mut-{kind}"},
                        self.sv,
                    )
                t_mut.join(timeout=5.0)

                self.assertEqual(code, 200, resp)
                self.assertEqual(launched, [plan_a["conversationId"], plan_c["conversationId"]])
                by_target = {d["targetId"]: d for d in resp["dispatched"]}
                self.assertEqual(by_target[plan_a["id"]]["state"], "running")
                self.assertEqual(by_target[plan_c["id"]]["state"], "running")
                self.assertEqual(by_target[plan_b["id"]]["state"], "skipped")
                self.assertEqual(by_target[plan_b["id"]]["reasonCode"], expected_reason[kind])
                self.assertNotIn("scheduledRunId", by_target[plan_b["id"]])

                if kind != "deleted":
                    with scheduled_tasks._database() as db:
                        rows = [
                            json.loads(r[0])
                            for r in db.execute("SELECT data FROM runs WHERE plan_id=?", (plan_b["id"],)).fetchall()
                        ]
                    self.assertEqual([r["id"] for r in rows], [old_wait["id"]])
                    self.assertEqual(rows[0]["state"], "waiting")

    def test_p1_14_targeted_plan_conversation_manual_overlap_dedup_and_approval_preserved(self):
        """P1-14 regression: targeted planId, shortcut trigger, conversation wake, manual run-now, overlap, dedup, and agent approval remain intact."""
        # 1. Explicit targeted planId trigger still works even when plan is paused!
        paused_plan = self.create_plan(title="定向触发暂停计划", enabled=False)
        launched = []
        self.sv.PROCS = {}

        def fake_launch(directory, text, **options):
            RT.register(directory, os.getpid())
            launched.append(directory.name)
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            c1, r1 = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "other.topic", "eventId": "evt-targeted-paused-1", "planId": paused_plan["id"]},
                self.sv,
            )
        self.assertEqual(c1, 200, r1)
        self.assertEqual(r1["dispatched"][0]["state"], "running")
        self.assertEqual(launched, [paused_plan["conversationId"]])

        # 2. Overlap while active + dedup on duplicate eventId
        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            c_dup, r_dup = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "other.topic", "eventId": "evt-targeted-paused-1", "planId": paused_plan["id"]},
                self.sv,
            )
            c_ov, r_ov = self.sched("POST", f"/{paused_plan['id']}/trigger", {
                "eventId": "evt-targeted-overlap-2",
            })
        self.assertEqual(c_dup, 200)
        self.assertTrue(r_dup["deduplicated"])
        self.assertEqual(c_ov, 200)
        self.assertEqual(r_ov["dispatched"][0]["state"], "skipped")
        self.assertEqual(r_ov["dispatched"][0]["reasonCode"], "overlap")
        self.assertEqual(len(launched), 1)

        # 3. Manual run-now still blocked by overlap, deduped on same requestId
        c_m1, r_m1 = self.sched("POST", f"/{paused_plan['id']}/run-now", {
            "expectedRevision": paused_plan["revision"],
            "requestId": "manual-overlap-check",
        })
        c_m2, r_m2 = self.sched("POST", f"/{paused_plan['id']}/run-now", {
            "expectedRevision": paused_plan["revision"],
            "requestId": "manual-overlap-check",
        })
        self.assertEqual((c_m1, r_m1["state"], r_m1["reasonCode"]), (202, "skipped", "overlap"))
        self.assertEqual((c_m2, r_m2["id"]), (200, r_m1["id"]))

        # 4. Conversation wake (idle -> running)
        _, chat = self.call("POST", body={"title": "定向会话唤醒"})
        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            c_conv, r_conv = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"conversationId": chat["id"], "event": "conv.ping", "eventId": "evt-conv-ping-1"},
                self.sv,
            )
        self.assertEqual(c_conv, 200, r_conv)
        self.assertEqual(r_conv["dispatched"][0]["state"], "running")

        # 5. Agent toggle_scheduled_task still requires human approval (human_only=True)
        prof = permissions.default_profile()
        permissions.route("POST", [], {"mode": "full", "expectedRevision": prof["revision"], "confirm": True})
        permissions.freeze("run-approve-check", chat["id"])
        seen_approval = {}
        done = threading.Event()

        def responder():
            deadline = time.time() + 5.0
            while time.time() < deadline and not done.is_set():
                pending = [r for r in permissions.listing(session=chat["id"]) if r["state"] == "pending"]
                if pending:
                    req = pending[0]
                    seen_approval["kind"] = req["action"].get("kind")
                    permissions.route("POST", [req["id"]], {"decision": "allow", "fingerprint": req["fingerprint"]})
                    return
                time.sleep(0.02)

        t_resp = threading.Thread(target=responder, daemon=True)
        t_resp.start()
        try:
            res = agent_gateway.dispatch(
                chat["id"],
                dict(
                    operation="schedule-toggle",
                    context=dict(
                        sessionId=chat["id"], runId="run-approve-check", actionId="act-toggle-1",
                        tool="toggle_scheduled_task", nativeExecutor=True, role="executor",
                    ),
                    args=dict(plan_id=paused_plan["id"], enabled=True, expected_revision=paused_plan["revision"]),
                ),
                lambda: None,
                self.sv,
            )
        finally:
            done.set()
            t_resp.join(timeout=2.0)
        self.assertTrue(res["ok"])
        self.assertEqual(seen_approval.get("kind"), "scheduled-task-toggle")

    def test_p1_14_p0_05_force_stop_timeout_paused_plan_not_revived_by_stale_broadcast(self):
        """P1-14 + P0-05: A plan paused by P0-05 force-stop timeout is NOT revived by an in-flight stale broadcast even after its stubborn run exits."""
        plan_a = self.create_plan(title="P0-05 Broadcast A", timing={"frequency": "event", "eventTopic": "deploy.ok"})
        plan_b = self.create_plan(title="P0-05 Broadcast B", timing={"frequency": "event", "eventTopic": "deploy.ok"})

        b_conv = plan_b["conversationId"]
        b_dir = self.sv._resolve_sid(b_conv)
        RT.register(b_dir, os.getpid())
        live_run_id = RT.read(b_dir)["run_id"]
        self._insert_run(plan_b, runId=live_run_id, activeRunId=live_run_id, state="running")
        stubborn = _ControllableHandle(exit_code=None)
        self.sv.PROCS = {b_conv: stubborn}

        launched = []

        def launch_fn(directory, text, **options):
            RT.register(directory, os.getpid())
            launched.append(directory.name)
            return 200, {"pid": os.getpid()}

        after_a = threading.Event()
        release_a = threading.Event()
        delete_outcome = {}
        orig_dispatch = scheduled_tasks._dispatch_event_to_plan

        def wrapped(plan_id, **kwargs):
            out = orig_dispatch(plan_id, **kwargs)
            if plan_id == plan_a["id"]:
                after_a.set()
                self.assertTrue(release_a.wait(timeout=5.0))
            return out

        def run_p0_05_force_stop():
            try:
                self.assertTrue(after_a.wait(timeout=5.0))
                with (
                    patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.35),
                    patch.object(workbench, "conversation_route", return_value=(200, {"ok": True, "state": "stopping"})),
                ):
                    c, body = self.sched("POST", f"/{plan_b['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan_b["revision"],
                        "forceStop": True,
                        "deleteConversation": False,
                    })
                delete_outcome["code"] = c
                delete_outcome["err_code"] = body.get("code")
                # Even if the stubborn process exits RIGHT BEFORE broadcast reaches B:
                stubborn.exit_code = 0
                self._write_exited_runtime(b_dir, run_id=live_run_id, state="interrupted", outcome="paused", checkpoint_status="paused")
            finally:
                release_a.set()

        t_del = threading.Thread(target=run_p0_05_force_stop, daemon=True)
        t_del.start()
        with (
            patch.object(self.sv, "_continue", side_effect=launch_fn),
            patch.object(scheduled_tasks, "_dispatch_event_to_plan", side_effect=wrapped),
        ):
            c_bc, r_bc = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "deploy.ok", "eventId": "evt-p0-05-race"},
                self.sv,
            )
        t_del.join(timeout=5.0)

        self.assertEqual(delete_outcome, {"code": 409, "err_code": "schedule_active_run"})
        self.assertTrue(stubborn.terminated and stubborn.killed)
        self.assertEqual(c_bc, 200, r_bc)
        self.assertEqual(launched, [plan_a["conversationId"]])
        by_target = {d["targetId"]: d for d in r_bc["dispatched"]}
        self.assertEqual(by_target[plan_b["id"]]["state"], "skipped")
        self.assertEqual(by_target[plan_b["id"]]["reasonCode"], "plan_disabled")

        # Plan B preserved, still paused, no new event run created!
        c_get, still_b = self.sched("GET", f"/{plan_b['id']}")
        self.assertEqual(c_get, 200)
        self.assertFalse(still_b["enabled"])
        _, b_runs = self.sched("GET", f"/{plan_b['id']}/runs")
        self.assertEqual(len(b_runs["runs"]), 1)

    # ═══════════════════════════════════════════════════════════════════════
    # P1-15: Cross-process in-flight dispatch visibility & reconciliation
    # ═══════════════════════════════════════════════════════════════════════

    def test_p1_15_two_context_in_flight_visibility_convergence_and_overlap_release(self):
        """P1-15 deterministic two-context timing: B in-flight stays healthy within grace, converges from unknown without restart, blocks overlap while live, frees after exit."""
        plan = self.create_plan(title="P1-15 Two-Context Plan", timing={"frequency": "event", "eventTopic": "sync.run"})
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        scheduler_a = scheduled_tasks.Scheduler(self.sv)
        self.sv.PROCS = {}
        launch_count = 0

        # ── Part 1: B paused mid-dispatch within grace -> A observes (separate _ACTIVE_DISPATCH_RUN_IDS) -> NOT marked unknown ──
        observed_states = {}

        def slow_launch_within_grace(directory, text, **options):
            nonlocal launch_count
            launch_count += 1
            # Context A observes with its OWN empty _ACTIVE_DISPATCH_RUN_IDS while B is in-flight before operations.finish!
            self._observe_in_separate_context(scheduler_a, recover=False)
            _, runs_mid = self.sched("GET", f"/{plan['id']}/runs")
            observed_states["mid_inflight_state"] = runs_mid["runs"][0]["state"]
            observed_states["mid_inflight_dispatch"] = runs_mid["runs"][0]["dispatchState"]
            # Overlap check while B is in-flight MUST skip
            _, ov_mid = self.sched("POST", f"/{plan['id']}/run-now", {
                "expectedRevision": plan["revision"],
                "requestId": "req-overlap-mid-dispatch",
            })
            observed_states["mid_overlap_state"] = ov_mid["state"]
            observed_states["mid_overlap_reason"] = ov_mid.get("reasonCode")
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=slow_launch_within_grace):
            c1, r1 = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "sync.run", "eventId": "evt-p1-15-ctx-1", "planId": plan["id"]},
                self.sv,
            )
        self.assertEqual(c1, 200, r1)
        self.assertEqual(launch_count, 1)
        self.assertEqual(observed_states["mid_inflight_state"], "dispatching")
        self.assertEqual(observed_states["mid_inflight_dispatch"], "sending")
        self.assertEqual(observed_states["mid_overlap_state"], "skipped")
        self.assertEqual(observed_states["mid_overlap_reason"], "overlap")

        sched_run_id = r1["dispatched"][0]["scheduledRunId"]
        real_run_id = r1["dispatched"][0]["runId"]
        self.assertEqual(r1["dispatched"][0]["state"], "running")

        # While live: A observes -> stays running/accepted; overlap still blocks!
        self._observe_in_separate_context(scheduler_a, recover=False)
        _, live_row = self.sched("GET", f"/{plan['id']}/runs/{sched_run_id}")
        self.assertEqual(live_row["state"], "running")
        self.assertEqual(live_row["dispatchState"], "accepted")
        self.assertEqual(live_row["runId"], real_run_id)
        _, ov_live = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "req-overlap-live",
        })
        self.assertEqual((ov_live["state"], ov_live.get("reasonCode")), ("skipped", "overlap"))

        # Process exits -> A observes WITHOUT restart -> settles to completed -> overlap freed!
        self._write_exited_runtime(conv_dir, run_id=real_run_id, state="completed", outcome="success", checkpoint_status="success")
        self._observe_in_separate_context(scheduler_a, recover=False)
        _, done_row = self.sched("GET", f"/{plan['id']}/runs/{sched_run_id}")
        self.assertEqual(done_row["state"], "completed")
        self.assertEqual(done_row["dispatchState"], "accepted")
        self.assertIsNotNone(done_row["endedAt"])

        # ── Part 2: Grace expired -> A temporarily marks unknown -> B finishes operations.finish (even without saving runs!) -> A._observe(False) converges without restart! ──
        plan2 = self.create_plan(title="P1-15 Unknown Convergence Plan", timing={"frequency": "event", "eventTopic": "sync.conv"})
        conv2_dir = self.sv._resolve_sid(plan2["conversationId"])
        launch_count_2 = 0

        def slow_launch_past_grace(directory, text, **options):
            nonlocal launch_count_2
            launch_count_2 += 1
            # Backdate dispatchStartedAt past DISPATCH_IN_FLIGHT_GRACE_SECONDS so Context A marks unknown
            with scheduled_tasks._database(write=True) as db:
                row = json.loads(db.execute("SELECT data FROM runs WHERE plan_id=?", (plan2["id"],)).fetchone()[0])
                scheduled_tasks._put_run(
                    db, row, dispatchStartedAt=time.time() - scheduled_tasks.DISPATCH_IN_FLIGHT_GRACE_SECONDS - 10
                )
            self._observe_in_separate_context(scheduler_a, recover=False)
            _, mid = self.sched("GET", f"/{plan2['id']}/runs")
            self.assertEqual(mid["runs"][0]["state"], "unknown")
            self.assertEqual(mid["runs"][0]["dispatchState"], "unknown")
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        # Simulate B completing operations.finish while B's final DB save is skipped (e.g. crash right after finish),
        # so ONLY Context A's _observe(False) reconciles unknown -> accepted -> running -> completed!
        orig_save_trans = scheduled_tasks._save_dispatch_transition

        def drop_only_final_accept(original, **changes):
            if changes.get("dispatchState") == "accepted":
                return original
            return orig_save_trans(original, **changes)

        with (
            patch.object(self.sv, "_continue", side_effect=slow_launch_past_grace),
            patch.object(scheduled_tasks, "_save_dispatch_transition", side_effect=drop_only_final_accept),
        ):
            c2, r2 = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "sync.conv", "eventId": "evt-p1-15-ctx-2", "planId": plan2["id"]},
                self.sv,
            )
        self.assertEqual(c2, 200, r2)
        self.assertEqual(launch_count_2, 1)
        run2_id = r2["dispatched"][0]["scheduledRunId"]

        # DB is currently unknown/unknown, while operations receipt is completed with valid runId!
        _, pre_rec = self.sched("GET", f"/{plan2['id']}/runs/{run2_id}")
        self.assertEqual((pre_rec["state"], pre_rec["dispatchState"]), ("unknown", "unknown"))

        # Context A runs _observe(False) WITHOUT restarting -> converges cleanly to accepted/running!
        self._observe_in_separate_context(scheduler_a, recover=False)
        _, post_rec = self.sched("GET", f"/{plan2['id']}/runs/{run2_id}")
        self.assertEqual(post_rec["dispatchState"], "accepted")
        self.assertEqual(post_rec["state"], "running")
        self.assertEqual(post_rec["runId"], RT.read(conv2_dir)["run_id"])
        self.assertIsNone(post_rec["reasonCode"])

        # After process exits, Context A runs _observe(False) -> settles to completed and next trigger succeeds!
        self._write_exited_runtime(conv2_dir, run_id=post_rec["runId"], state="completed", outcome="success", checkpoint_status="success")
        self._observe_in_separate_context(scheduler_a, recover=False)
        _, final2 = self.sched("GET", f"/{plan2['id']}/runs/{run2_id}")
        self.assertEqual(final2["state"], "completed")
        self.assertEqual(final2["dispatchState"], "accepted")

        c_next, r_next = self.sched("POST", f"/{plan2['id']}/run-now", {
            "expectedRevision": plan2["revision"],
            "requestId": "req-after-convergence",
        })
        self.assertEqual((c_next, r_next["state"]), (202, "queued"))

    def test_p1_15_out_of_order_receipts_and_stale_cas_protection(self):
        """P1-15 CAS safety: late/out-of-order writes, mismatched receipts, cancelled runs, and stale generations never clobber newer/terminal states."""
        plan = self.create_plan(title="P1-15 CAS Guard Plan")
        conv_id = plan["conversationId"]
        scheduler = scheduled_tasks.Scheduler(self.sv)

        # 1. Completed run is NOT regressed back to running by a stale dispatch save
        rec_done = self._insert_run(
            plan,
            state="dispatching",
            dispatchState="sending",
            dispatchReceiptId="schedule_cas_1",
            dispatchGeneration=1,
            runId=None,
            activeRunId=None,
        )
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(
                db, rec_done,
                state="completed", dispatchState="accepted",
                runId="real-run-1", activeRunId="real-run-1", endedAt=time.time(),
            )
        after_stale_accept = scheduled_tasks._save_dispatch_transition(
            rec_done,
            state="running", dispatchState="accepted", runId="stale-run-x", activeRunId="stale-run-x",
        )
        self.assertEqual(after_stale_accept["state"], "completed")
        self.assertEqual(after_stale_accept["runId"], "real-run-1")

        # 2. Accepted running run is NOT clobbered back to unknown by a stale observer snapshot
        rec_live = self._insert_run(
            plan,
            state="dispatching",
            dispatchState="sending",
            dispatchReceiptId="schedule_cas_2",
            dispatchGeneration=1,
            runId=None,
            activeRunId=None,
        )
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(
                db, rec_live,
                state="running", dispatchState="accepted", runId="real-run-2", activeRunId="real-run-2",
            )
        after_stale_unk = scheduled_tasks._save_dispatch_transition(
            rec_live, dispatchState="unknown", **scheduled_tasks._unknown("schedule_dispatch_unknown", "stale")
        )
        self.assertEqual(after_stale_unk["state"], "running")
        self.assertEqual(after_stale_unk["dispatchState"], "accepted")

        # 3. Cancelled / stopped run is NOT resurrected by late receipt or late dispatch save
        rec_stopped = self._insert_run(
            plan,
            state="unknown",
            dispatchState="unknown",
            dispatchReceiptId="schedule_cas_3",
            dispatchGeneration=1,
            runId=None,
            activeRunId=None,
        )
        operations.claim(workbench.P.data_root(), "schedule_cas_3", "/send", {"k": 3})
        operations.finish(workbench.P.data_root(), "schedule_cas_3", 200, {
            "scheduledRunId": rec_stopped["id"],
            "conversationId": conv_id,
            "runId": "late-run-3",
            "startedAt": time.time(),
        })
        with scheduled_tasks._database(write=True) as db:
            scheduled_tasks._put_run(
                db, rec_stopped,
                state="stopped", stopRequestedAt=time.time(), endedAt=time.time(),
                reasonCode="user_stopped", reason="用户已结束",
            )
        after_late = scheduled_tasks._save_dispatch_transition(
            rec_stopped, state="running", dispatchState="accepted", runId="late-run-3", activeRunId="late-run-3"
        )
        self.assertEqual(after_late["state"], "stopped")
        self._observe_in_separate_context(scheduler, recover=False)
        _, still_stopped = self.sched("GET", f"/{plan['id']}/runs/{rec_stopped['id']}")
        self.assertEqual(still_stopped["state"], "stopped")

        # 4. Mismatched scheduledRunId / conversationId in receipt is NEVER accepted
        rec_mismatch = self._insert_run(
            plan,
            state="dispatching",
            dispatchState="sending",
            dispatchReceiptId="schedule_cas_4",
            dispatchGeneration=1,
            dispatchOwnerPid=99999999,
            dispatchOwnerIdentity="dead-owner",
            runId=None,
            activeRunId=None,
        )
        operations.claim(workbench.P.data_root(), "schedule_cas_4", "/send", {"k": 4})
        operations.finish(workbench.P.data_root(), "schedule_cas_4", 200, {
            "scheduledRunId": "wrong-run-id",
            "conversationId": conv_id,
            "runId": "rogue-run",
        })
        self._observe_in_separate_context(scheduler, recover=False)
        _, mm_after = self.sched("GET", f"/{plan['id']}/runs/{rec_mismatch['id']}")
        self.assertEqual((mm_after["state"], mm_after["dispatchState"]), ("unknown", "unknown"))
        self.assertIsNone(mm_after["runId"])

        # 5. Stale dispatchGeneration is rejected by CAS
        rec_gen = self._insert_run(
            plan,
            state="unknown",
            dispatchState="unknown",
            dispatchReceiptId="schedule_cas_5",
            dispatchGeneration=2,
            runId=None,
            activeRunId=None,
        )
        stale_gen_copy = dict(rec_gen, dispatchGeneration=1)
        res_gen = scheduled_tasks._save_dispatch_transition(
            stale_gen_copy, state="running", dispatchState="accepted", runId="old-gen-run"
        )
        self.assertEqual(res_gen["state"], "unknown")
        self.assertIsNone(res_gen["runId"])

    def test_p1_15_explicit_reject_crashes_before_after_send_restart_and_dup_event(self):
        """P1-15 failure matrix: explicit reject, crash before send, crash after send, scheduler restart + OPS.recover, and duplicate eventId."""
        scheduler = scheduled_tasks.Scheduler(self.sv)
        root = workbench.P.data_root()

        # ── 1. Explicit reject (HTTP 409) converges unknown -> failed/rejected without auto-resend ──
        p_rej = self.create_plan(title="P1-15 Explicit Reject", timing={"frequency": "event", "eventTopic": "t.rej"})
        send_calls = 0

        def reject_send(directory, text, **options):
            nonlocal send_calls
            send_calls += 1
            return 409, {"code": "active_run", "error": "会话忙碌拒绝发送"}

        with patch.object(self.sv, "_continue", side_effect=reject_send):
            c_r, body_r = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "t.rej", "eventId": "evt-explicit-reject", "planId": p_rej["id"]},
                self.sv,
            )
        self.assertEqual(c_r, 200, body_r)
        self.assertEqual(send_calls, 1)
        rej_run_id = body_r["dispatched"][0]["scheduledRunId"]
        _, rej_row = self.sched("GET", f"/{p_rej['id']}/runs/{rej_run_id}")
        self.assertEqual((rej_row["state"], rej_row["dispatchState"], rej_row["reasonCode"]), ("failed", "rejected", "active_run"))
        # Next trigger is NOT blocked by overlap
        c_after_rej, r_after_rej = self.sched("POST", f"/{p_rej['id']}/run-now", {
            "expectedRevision": p_rej["revision"],
            "requestId": "req-after-reject",
        })
        self.assertEqual((c_after_rej, r_after_rej["state"]), (202, "queued"))

        # ── 2. Dispatcher crash BEFORE operations.claim (before send) -> sealed not_dispatched & failed, frees overlap, zero sends ──
        p_pre = self.create_plan(title="P1-15 Crash Pre-Send")
        dead_child = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_child.wait(timeout=5)
        pre_rec = self._insert_run(
            p_pre,
            state="dispatching",
            dispatchState="sending",
            dispatchReceiptId="schedule_crash_pre",
            dispatchOwnerPid=dead_child.pid,
            dispatchOwnerIdentity="dead-pre-send",
            dispatchStartedAt=time.time(),
            dispatchGeneration=1,
            runId=None,
            activeRunId=None,
        )
        self._observe_in_separate_context(scheduler, recover=False)
        _, pre_after = self.sched("GET", f"/{p_pre['id']}/runs/{pre_rec['id']}")
        self.assertEqual(pre_after["state"], "failed")
        self.assertEqual(pre_after["dispatchState"], "not_dispatched")
        self.assertEqual(pre_after["reasonCode"], "schedule_dispatch_aborted")
        # Receipt is durably sealed as not_dispatched so a late claim can NEVER execute
        sealed_receipt = operations.get(root, "schedule_crash_pre")
        self.assertIsNotNone(sealed_receipt)
        self.assertEqual(sealed_receipt["state"], "not_dispatched")
        fresh, _ = operations.claim(root, "schedule_crash_pre", "/send", {"late": True})
        self.assertFalse(fresh)
        # Subsequent trigger is allowed (not permanently blocked)
        c_pre_next, r_pre_next = self.sched("POST", f"/{p_pre['id']}/run-now", {
            "expectedRevision": p_pre["revision"],
            "requestId": "req-after-pre-crash",
        })
        self.assertEqual((c_pre_next, r_pre_next["state"]), (202, "queued"))

        # ── 3. Dispatcher crash AFTER operations.claim (before finish) -> stays inspectable unknown, NO fake success, NO auto-resend ──
        p_post = self.create_plan(title="P1-15 Crash Post-Claim", timing={"frequency": "event", "eventTopic": "t.post"})
        post_rec = self._insert_run(
            p_post,
            state="dispatching",
            dispatchState="sending",
            dispatchReceiptId="schedule_crash_post",
            dispatchOwnerPid=dead_child.pid,
            dispatchOwnerIdentity="dead-post-claim",
            dispatchStartedAt=time.time(),
            dispatchGeneration=1,
            runId=None,
            activeRunId=None,
        )
        operations.claim(root, "schedule_crash_post", "/send", {"post": True})
        post_sends = 0
        with patch.object(self.sv, "_continue", side_effect=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must never auto-resend"))):
            self._observe_in_separate_context(scheduler, recover=False)
            self._observe_in_separate_context(scheduler, recover=True)
        _, post_after = self.sched("GET", f"/{p_post['id']}/runs/{post_rec['id']}")
        self.assertEqual((post_after["state"], post_after["dispatchState"]), ("unknown", "unknown"))
        self.assertEqual(post_after["reasonCode"], "schedule_dispatch_unknown")
        self.assertIsNone(post_after["runId"])
        # Even a new event does NOT silently erase the unverifiable unresolved dispatch record!
        with patch.object(self.sv, "_continue", side_effect=lambda *a, **kw: (post_sends + 1)):
            c_post_ev, r_post_ev = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "t.post", "eventId": "evt-post-crash-blocked", "planId": p_post["id"]},
                self.sv,
            )
        self.assertEqual(c_post_ev, 200)
        self.assertEqual(r_post_ev["dispatched"][0]["state"], "skipped")
        self.assertEqual(r_post_ev["dispatched"][0]["reasonCode"], "overlap")
        _, still_unk = self.sched("GET", f"/{p_post['id']}/runs/{post_rec['id']}")
        self.assertEqual(still_unk["state"], "unknown")

        # ── 4. Scheduler-owner restart (OPS.recover + recover=True) while live dispatcher B is mid-send ──
        p_rst = self.create_plan(title="P1-15 Scheduler Restart", timing={"frequency": "event", "eventTopic": "t.rst"})
        rst_dir = self.sv._resolve_sid(p_rst["conversationId"])
        rst_launches = 0

        def launch_across_restart(directory, text, **options):
            nonlocal rst_launches
            rst_launches += 1
            # Simulate Scheduler A restarting right now: OPS.recover() flips processing -> unknown (response=None),
            # then new Scheduler A2 runs _observe(recover=True) while live B is still in flight!
            operations.recover(root)
            scheduler_restarted = scheduled_tasks.Scheduler(self.sv)
            self._observe_in_separate_context(scheduler_restarted, recover=True)
            _, mid = self.sched("GET", f"/{p_rst['id']}/runs")
            self.assertEqual(mid["runs"][0]["state"], "dispatching")
            self.assertEqual(mid["runs"][0]["dispatchState"], "sending")
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=launch_across_restart):
            c_rst, r_rst = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "t.rst", "eventId": "evt-scheduler-restart", "planId": p_rst["id"]},
                self.sv,
            )
            # Duplicate eventId replay -> deduplicated=True, zero extra launches!
            c_rst_dup, r_rst_dup = workbench.handle(
                "POST", EVENTS_TRIGGER, {},
                {"event": "t.rst", "eventId": "evt-scheduler-restart", "planId": p_rst["id"]},
                self.sv,
            )
        self.assertEqual(c_rst, 200, r_rst)
        self.assertEqual(rst_launches, 1)
        self.assertEqual(c_rst_dup, 200)
        self.assertTrue(r_rst_dup["deduplicated"])
        self.assertEqual(r_rst["dispatched"][0]["state"], "running")

        rst_run_id = r_rst["dispatched"][0]["scheduledRunId"]
        native_rst_id = r_rst["dispatched"][0]["runId"]
        self._write_exited_runtime(rst_dir, run_id=native_rst_id, state="completed", outcome="success", checkpoint_status="success")
        scheduler_a2 = scheduled_tasks.Scheduler(self.sv)
        self._observe_in_separate_context(scheduler_a2, recover=False)
        _, final_rst = self.sched("GET", f"/{p_rst['id']}/runs/{rst_run_id}")
        self.assertEqual((final_rst["state"], final_rst["dispatchState"]), ("completed", "accepted"))

    def test_p1_15_real_two_python_processes_exact_barrier_race(self):
        """P1-15 real two OS Python processes sharing temp data root with deterministic file barrier between dispatch & finish."""
        plan = self.create_plan(title="P1-15 Two-OS-Proc Barrier", timing={"frequency": "event", "eventTopic": "os.race"})
        conv_id = plan["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_id)

        # Spawn Child Process B (event dispatcher) that pauses on a temp barrier file right after
        # dispatching/sending + operations.claim, BEFORE RT.register & operations.finish!
        entered_file = self.root / "b_entered.json"
        release_file = self.root / "b_release.flag"
        result_file = self.root / "b_result.json"

        child_b_script = f"""
import json, os, sys, time
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {str(ROOT)!r})
from loop import runtime as RT, scheduled_tasks, workbench as W

root = Path({str(self.root)!r})
entered = Path({str(entered_file)!r})
release = Path({str(release_file)!r})
out_file = Path({str(result_file)!r})

class LocalSV:
    APP = root
    POLICY = "trusted"
    PROCS = {{}}
    def _resolve_sid(self, ident):
        p = root / ident
        return p if p.is_dir() else None
    def _active_proc(self, d):
        return None
    def _continue(self, directory, text, **kw):
        with scheduled_tasks._database() as db:
            row = json.loads(db.execute("SELECT data FROM runs WHERE plan_id=?", ({plan["id"]!r},)).fetchone()[0])
        entered.write_text(json.dumps({{
            "pid": os.getpid(),
            "active_ids": sorted(scheduled_tasks._ACTIVE_DISPATCH_RUN_IDS),
            "run_id": row["id"],
            "state": row["state"],
            "dispatchState": row["dispatchState"],
            "dispatchOwnerPid": row.get("dispatchOwnerPid"),
        }}), encoding="utf-8")
        deadline = time.monotonic() + 15.0
        while not release.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        RT.register(directory, os.getpid())
        return 200, {{"pid": os.getpid()}}

sv = LocalSV()
with patch.object(W.P, "data_root", return_value=root):
    code, resp = W.handle(
        "POST", {EVENTS_TRIGGER!r}, {{}},
        {{"event": "os.race", "eventId": "evt-two-os-proc-1", "planId": {plan["id"]!r}}},
        sv,
    )
out_file.write_text(json.dumps({{"pid": os.getpid(), "code": code, "resp": resp}}), encoding="utf-8")
"""
        proc_b = subprocess.Popen(
            [sys.executable, "-c", child_b_script],
            cwd=str(ROOT),
            env=_clean_subprocess_env(HARNESS_DATA=str(self.root)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.addCleanup(_stop_proc, proc_b)

        self.assertTrue(
            self._wait_until(lambda: entered_file.is_file() or proc_b.poll() is not None, timeout=10.0),
            "Child Process B did not reach dispatch barrier",
        )
        if proc_b.poll() is not None:
            err_text = proc_b.stderr.read() if proc_b.stderr else ""
            self.fail(f"Child B exited early rc={proc_b.returncode}: {err_text}")
        b_snap = json.loads(entered_file.read_text(encoding="utf-8"))
        self.assertEqual(b_snap["pid"], proc_b.pid)
        self.assertEqual(b_snap["dispatchOwnerPid"], proc_b.pid)
        self.assertEqual(b_snap["state"], "dispatching")
        self.assertEqual(b_snap["dispatchState"], "sending")

        # Run Child Process A (independent OS process, separate PID & empty _ACTIVE_DISPATCH_RUN_IDS!)
        def run_child_a_observe():
            child_a_script = f"""
import json, os, sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, {str(ROOT)!r})
from loop import scheduled_tasks, workbench as W
root = Path({str(self.root)!r})
class LocalSV:
    APP = root
    PROCS = {{}}
    def _resolve_sid(self, ident):
        p = root / ident
        return p if p.is_dir() else None
    def _active_proc(self, d):
        return None
with patch.object(W.P, "data_root", return_value=root):
    sched = scheduled_tasks.Scheduler(LocalSV())
    active_before = sorted(scheduled_tasks._ACTIVE_DISPATCH_RUN_IDS)
    sched._observe(False)
    with scheduled_tasks._database() as db:
        rows = [json.loads(r[0]) for r in db.execute("SELECT data FROM runs WHERE plan_id=?", ({plan["id"]!r},)).fetchall()]
print(json.dumps({{
    "pid": os.getpid(),
    "active_ids": active_before,
    "runs": [{{"id": r["id"], "state": r["state"], "dispatchState": r["dispatchState"],
               "runId": r.get("runId"), "reasonCode": r.get("reasonCode")}} for r in rows],
}}))
"""
            out = subprocess.check_output(
                [sys.executable, "-c", child_a_script],
                cwd=str(ROOT),
                env=_clean_subprocess_env(HARNESS_DATA=str(self.root)),
                text=True,
                encoding="utf-8",
                timeout=15.0,
            )
            return json.loads(out.strip())

        a_mid = run_child_a_observe()
        self.assertNotEqual(a_mid["pid"], proc_b.pid)
        self.assertEqual(a_mid["active_ids"], [])
        self.assertEqual(a_mid["runs"][0]["state"], "dispatching")
        self.assertEqual(a_mid["runs"][0]["dispatchState"], "sending")

        # Release Child B -> completes RT.register + operations.finish + DB update!
        release_file.write_text("go", encoding="utf-8")
        rc_b = proc_b.wait(timeout=10.0)
        if rc_b != 0:
            err_text = proc_b.stderr.read() if proc_b.stderr else ""
            self.fail(f"Child B failed rc={rc_b}: {err_text}")
        b_done = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(b_done["code"], 200, b_done)
        self.assertEqual(b_done["resp"]["dispatched"][0]["state"], "running")
        native_run_id = b_done["resp"]["dispatched"][0]["runId"]

        # Child B exited, simulate terminal checkpoint/runtime exit -> Child A observes WITHOUT restart -> completed!
        self._write_exited_runtime(conv_dir, run_id=native_run_id, state="completed", outcome="success", checkpoint_status="success")
        a_final = run_child_a_observe()
        self.assertEqual(a_final["runs"][0]["state"], "completed")
        self.assertEqual(a_final["runs"][0]["dispatchState"], "accepted")
        self.assertEqual(a_final["runs"][0]["runId"], native_run_id)

        # Next trigger succeeds cleanly!
        c_next, r_next = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "req-after-two-os-proc",
        })
        self.assertEqual((c_next, r_next["state"]), (202, "queued"))

    def test_p1_15_real_two_headless_servers_shared_data_root_single_owner_end_to_end(self):
        """P1-15 real two bin/server.py --headless processes sharing temp data root, separate ports/ready files, single scheduler owner, local fake LLM."""
        fake_llm = _FakeLocalOpenAIServer()
        self.addCleanup(fake_llm.close)

        tmp_dir = tempfile.TemporaryDirectory(prefix="modot-p1-15-servers-")
        self.addCleanup(tmp_dir.cleanup)
        base = Path(tmp_dir.name)
        data_dir = base / "shared-data"
        data_dir.mkdir(parents=True, exist_ok=True)
        ready_a_path = base / "ready-a.json"
        ready_b_path = base / "ready-b.json"

        models_path = base / "models.json"
        models_path.write_text(json.dumps({
            "version": 1,
            "main": "p-local-fake",
            "review": "",
            "plan": "",
            "vision": "",
            "atlas": "",
            "profiles": [{
                "id": "p-local-fake",
                "name": "Local Fake LLM",
                "base_url": fake_llm.base_url,
                "api_key": "sk-fake-local-test-only",
                "model": "fake-local-model",
            }],
        }), encoding="utf-8")

        server_env = _clean_subprocess_env(
            HARNESS_MODELS=str(models_path),
            HARNESS_HOOKS=str(base / "no-hooks.json"),
            HARNESS_HABITS=str(base / "no-habits.md"),
            HARNESS_HABITS_INDEX=str(base / "no-habits-index.json"),
            HARNESS_BASELINE_HITS=str(base / "no-hits.jsonl"),
            MODOT_DISABLE_CLI_PREWARM="1",
        )
        if os.environ.get("HARNESS_GIT"):
            server_env["HARNESS_GIT"] = os.environ["HARNESS_GIT"]

        # 1. Start Server A (becomes the single scheduler owner)
        proc_a = subprocess.Popen(
            [
                sys.executable, str(ROOT / "bin" / "server.py"),
                "--data-dir", str(data_dir),
                "--port", "0",
                "--headless",
                "--ready-file", str(ready_a_path),
            ],
            cwd=str(ROOT),
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.addCleanup(_stop_proc, proc_a)
        ready_a = _wait_ready_file(ready_a_path, proc_a)

        # Confirm Server A exclusively holds scheduled-tasks-owner.lock BEFORE starting Server B
        owner_lock_path = data_dir / "runs" / "workbench" / "scheduled-tasks-owner.lock"

        def owner_lock_held():
            probe = FileLock(owner_lock_path, timeout=0)
            if probe.acquire():
                probe.release()
                return False
            return True

        self.assertTrue(
            self._wait_until(owner_lock_held, timeout=10.0),
            "Server A did not acquire scheduled-tasks-owner.lock",
        )

        # 2. Start Server B sharing the EXACT SAME --data-dir on its own port & ready file
        proc_b = subprocess.Popen(
            [
                sys.executable, str(ROOT / "bin" / "server.py"),
                "--data-dir", str(data_dir),
                "--port", "0",
                "--headless",
                "--ready-file", str(ready_b_path),
            ],
            cwd=str(ROOT),
            env=server_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.addCleanup(_stop_proc, proc_b)
        ready_b = _wait_ready_file(ready_b_path, proc_b)

        self.assertNotEqual(ready_a["pid"], ready_b["pid"])
        self.assertNotEqual(ready_a["port"], ready_b["port"])
        self.assertNotEqual(ready_a["instanceId"], ready_b["instanceId"])
        self.assertTrue(owner_lock_held(), "Single scheduler owner lock must remain held by Server A")

        token = Path(ready_a["tokenPath"]).read_text(encoding="utf-8").strip()
        self.assertTrue(token)
        url_a = ready_a["baseUrl"]
        url_b = ready_b["baseUrl"]

        # 3. Create event plan via Server A
        code_perm, perm_body = _http_json("GET", f"{url_a}/api/v2/permissions", token=token)
        self.assertEqual(code_perm, 200, perm_body)
        perm_rev = perm_body.get("revision") or 1
        perm_mode = perm_body.get("mode") or "ask"

        code_plan, plan = _http_json(
            "POST",
            f"{url_a}/api/v2/scheduled-tasks",
            token=token,
            body={
                "title": "Two-Server Real E2E Plan",
                "instructions": "Reply with one concise confirmation sentence.",
                "timing": {"frequency": "event", "eventTopic": "two.server.evt"},
                "target": {"projectId": None},
                "authority": {"mode": perm_mode, "expectedRevision": perm_rev},
                "modelProfileId": "p-local-fake",
                "confirm": True,
            },
        )
        self.assertEqual(code_plan, 201, plan)

        # 4. Trigger event on Server B (non-owner!) while fake LLM holds run-task.py live
        code_ev, resp_ev = _http_json(
            "POST",
            f"{url_b}/api/v2/events/trigger",
            token=token,
            body={
                "event": "two.server.evt",
                "eventId": "evt-real-two-server-1",
                "source": "integration-test",
            },
        )
        self.assertEqual(code_ev, 200, resp_ev)
        self.assertEqual(len(resp_ev["dispatched"]), 1)
        item = resp_ev["dispatched"][0]
        self.assertEqual(item["state"], "running", item)
        sched_run_id = item["scheduledRunId"]
        self.assertTrue(item.get("runId"), item)

        # Wait until real run-task.py actually hits our local fake LLM server (proves live subprocess!)
        self.assertTrue(fake_llm.request_seen.wait(timeout=15.0), "run-task.py did not contact local fake LLM")

        # Let Server A's live scheduler loop poll at least 2 cycles (>1.0s) while Server B's child is LIVE
        time.sleep(1.2)
        c_mid, mid_run = _http_json(
            "GET", f"{url_a}/api/v2/scheduled-tasks/{plan['id']}/runs/{sched_run_id}", token=token
        )
        self.assertEqual(c_mid, 200, mid_run)
        self.assertEqual(mid_run["dispatchState"], "accepted", mid_run)
        self.assertEqual(mid_run["state"], "running", mid_run)

        # Overlap check on Server A while Server B's process is live -> skipped/overlap!
        c_ov, r_ov = _http_json(
            "POST",
            f"{url_a}/api/v2/scheduled-tasks/{plan['id']}/run-now",
            token=token,
            body={"expectedRevision": plan["revision"], "requestId": "two-srv-overlap-1"},
        )
        self.assertEqual((c_ov, r_ov.get("state"), r_ov.get("reasonCode")), (202, "skipped", "overlap"), r_ov)

        # 5. Release fake LLM -> run-task.py exits cleanly -> Server A automatically settles run to completed WITHOUT restarting!
        fake_llm.release_reply.set()
        settled_run = {}

        def run_settled():
            c_s, body_s = _http_json(
                "GET", f"{url_a}/api/v2/scheduled-tasks/{plan['id']}/runs/{sched_run_id}", token=token
            )
            if c_s == 200:
                settled_run.clear()
                settled_run.update(body_s)
                return body_s.get("state") in ("completed", "failed", "waiting")
            return False

        self.assertTrue(self._wait_until(run_settled, timeout=15.0, interval=0.1), settled_run)
        self.assertEqual(settled_run["state"], "completed", settled_run)
        self.assertEqual(settled_run["dispatchState"], "accepted", settled_run)
        self.assertIsNotNone(settled_run["endedAt"])

        # 6. Trigger a second event on Server B after exit -> succeeds cleanly (overlap freed!)
        fake_llm.request_seen.clear()
        c_ev2, resp_ev2 = _http_json(
            "POST",
            f"{url_b}/api/v2/events/trigger",
            token=token,
            body={
                "event": "two.server.evt",
                "eventId": "evt-real-two-server-2",
                "source": "integration-test",
            },
        )
        self.assertEqual(c_ev2, 200, resp_ev2)
        item2 = resp_ev2["dispatched"][0]
        self.assertEqual(item2["state"], "running", item2)
        self.assertTrue(fake_llm.request_seen.wait(timeout=15.0))

        run2_id = item2["scheduledRunId"]
        settled_run2 = {}

        def run2_settled():
            c_s, body_s = _http_json(
                "GET", f"{url_a}/api/v2/scheduled-tasks/{plan['id']}/runs/{run2_id}", token=token
            )
            if c_s == 200:
                settled_run2.clear()
                settled_run2.update(body_s)
                return body_s.get("state") == "completed"
            return False

        self.assertTrue(self._wait_until(run2_settled, timeout=15.0, interval=0.1), settled_run2)
        self.assertEqual(settled_run2["state"], "completed", settled_run2)
        self.assertEqual(fake_llm.call_count, 2)

        # 7. Graceful shutdown of both servers
        for u, p in ((url_b, proc_b), (url_a, proc_a)):
            c_sd, r_sd = _http_json(
                "POST", f"{u}/api/v2/lifecycle", token=token,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(c_sd, 200, r_sd)
            self.assertEqual(p.wait(timeout=15.0), 0)

    # ═══════════════════════════════════════════════════════════════════════
    # Combined Integration: P1-14 + P1-15 + P0-04 + P0-05
    # ═══════════════════════════════════════════════════════════════════════

    def test_combined_p1_14_p1_15_p0_04_p0_05_integration(self):
        """Combined: broadcast pause + P0-05 force-stop timeout + P0-04 concurrent handle prune/register + P1-15 cross-process observe."""
        topic = "combo.pipeline"
        plan_a = self.create_plan(title="Combo A", timing={"frequency": "event", "eventTopic": topic})
        plan_b = self.create_plan(title="Combo B (paused)", timing={"frequency": "event", "eventTopic": topic})
        plan_c = self.create_plan(title="Combo C (cross-proc)", timing={"frequency": "event", "eventTopic": topic})
        plan_d = self.create_plan(title="Combo D (P0-05)", timing={"frequency": "event", "eventTopic": topic})

        # Seed stubborn running process on D for P0-05 fail-closed pause
        d_conv = plan_d["conversationId"]
        d_dir = self.sv._resolve_sid(d_conv)
        RT.register(d_dir, os.getpid())
        d_live_run = RT.read(d_dir)["run_id"]
        self._insert_run(plan_d, runId=d_live_run, activeRunId=d_live_run, state="running")
        stubborn_d = _ControllableHandle(exit_code=None)
        self.sv.PROCS = {d_conv: stubborn_d}

        # Set up P0-04 scheduler with blocking handle prune + separate cross-process observer
        scheduler_main = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler_main
        scheduler_remote = scheduled_tasks.Scheduler(self.sv)

        prune_entered = threading.Event()
        prune_release = threading.Event()
        blocking_old = _BlockingHandle(prune_entered, prune_release, exit_code=0)
        scheduler_main.register_handle("old-finished-handle", blocking_old)

        launched = []
        created_handles = {}
        mid_cross_states = {}

        def combo_launch(directory, text, **options):
            conv_id = directory.name
            if conv_id == plan_c["conversationId"]:
                # Cross-process observer checks while C is in-flight!
                self._observe_in_separate_context(scheduler_remote, recover=False)
                _, c_runs = self.sched("GET", f"/{plan_c['id']}/runs")
                mid_cross_states["c_state"] = c_runs["runs"][0]["state"]
                mid_cross_states["c_dispatch"] = c_runs["runs"][0]["dispatchState"]
            proc = _ControllableHandle(exit_code=None, pid=os.getpid())
            self.sv.PROCS[conv_id] = proc
            created_handles[conv_id] = proc
            RT.register(directory, os.getpid())
            launched.append(conv_id)
            return 200, {"pid": os.getpid()}

        after_a = threading.Event()
        release_a = threading.Event()
        orig_dispatch = scheduled_tasks._dispatch_event_to_plan

        def wrapped_dispatch(plan_id, **kwargs):
            res = orig_dispatch(plan_id, **kwargs)
            if plan_id == plan_a["id"]:
                after_a.set()
                self.assertTrue(release_a.wait(timeout=5.0))
            return res

        # Background thread running P0-04 _observe (will block inside blocking_old.poll())
        obs_errors = []

        def run_main_obs():
            try:
                scheduler_main._observe(False)
            except BaseException as exc:
                obs_errors.append(exc)

        t_obs = threading.Thread(target=run_main_obs, daemon=True)
        t_obs.start()
        self.assertTrue(prune_entered.wait(timeout=5.0))

        p0_05_res = {}

        def mutate_b_and_d():
            try:
                self.assertTrue(after_a.wait(timeout=5.0))
                # Pause B via real route
                c_pb, _ = self.sched("POST", f"/{plan_b['id']}/enabled", {
                    "enabled": False, "expectedRevision": plan_b["revision"],
                })
                self.assertEqual(c_pb, 200)
                # Force-stop timeout on D -> P0-05 pauses D and fails closed 409
                with (
                    patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.35),
                    patch.object(workbench, "conversation_route", return_value=(200, {"ok": True, "state": "stopping"})),
                ):
                    c_pd, b_pd = self.sched("POST", f"/{plan_d['id']}/delete", {
                        "confirm": True, "expectedRevision": plan_d["revision"],
                        "forceStop": True, "deleteConversation": False,
                    })
                p0_05_res["code"] = c_pd
                p0_05_res["err_code"] = b_pd.get("code")
                # Even if D's stubborn proc exits before broadcast visits D, D remains paused & skipped!
                stubborn_d.exit_code = 0
                self._write_exited_runtime(d_dir, run_id=d_live_run, state="interrupted", outcome="paused", checkpoint_status="paused")
            finally:
                release_a.set()

        t_mut = threading.Thread(target=mutate_b_and_d, daemon=True)
        t_mut.start()
        try:
            with (
                patch.object(self.sv, "_continue", side_effect=combo_launch),
                patch.object(scheduled_tasks, "_dispatch_event_to_plan", side_effect=wrapped_dispatch),
            ):
                c_bc, r_bc = workbench.handle(
                    "POST", EVENTS_TRIGGER, {},
                    {"event": topic, "eventId": "evt-combo-all-1"},
                    self.sv,
                )
        finally:
            prune_release.set()
            t_mut.join(timeout=5.0)
            t_obs.join(timeout=5.0)

        self.assertEqual(obs_errors, [], obs_errors)
        self.assertEqual(p0_05_res, {"code": 409, "err_code": "schedule_active_run"})
        self.assertEqual(c_bc, 200, r_bc)

        # P1-14: ONLY A and C launched; B and D cleanly skipped!
        self.assertEqual(launched, [plan_a["conversationId"], plan_c["conversationId"]])
        by_target = {d["targetId"]: d for d in r_bc["dispatched"]}
        self.assertEqual(by_target[plan_a["id"]]["state"], "running")
        self.assertEqual(by_target[plan_c["id"]]["state"], "running")
        self.assertEqual(by_target[plan_b["id"]]["state"], "skipped")
        self.assertEqual(by_target[plan_b["id"]]["reasonCode"], "plan_disabled")
        self.assertEqual(by_target[plan_d["id"]]["state"], "skipped")
        self.assertEqual(by_target[plan_d["id"]]["reasonCode"], "plan_disabled")

        # P1-15: C was NOT marked unknown during cross-process observe!
        self.assertEqual(mid_cross_states, {"c_state": "dispatching", "c_dispatch": "sending"})

        # P0-04: old finished handle pruned, new live handles for A & C safely retained!
        self.assertFalse(scheduler_main.has_handle("old-finished-handle"))
        self.assertIs(scheduler_main.get_handle(by_target[plan_a["id"]]["scheduledRunId"]), created_handles[plan_a["conversationId"]])
        self.assertIs(scheduler_main.get_handle(by_target[plan_c["id"]]["scheduledRunId"]), created_handles[plan_c["conversationId"]])

        # C exits -> remote observer settles C to completed without restart -> next trigger allowed!
        c_run_id = by_target[plan_c["id"]]["scheduledRunId"]
        c_native_id = by_target[plan_c["id"]]["runId"]
        self._write_exited_runtime(self.sv._resolve_sid(plan_c["conversationId"]), run_id=c_native_id, state="completed", outcome="success", checkpoint_status="success")
        self._observe_in_separate_context(scheduler_remote, recover=False)
        _, c_final = self.sched("GET", f"/{plan_c['id']}/runs/{c_run_id}")
        self.assertEqual((c_final["state"], c_final["dispatchState"]), ("completed", "accepted"))
        self.assertEqual(scheduled_tasks._ACTIVE_DISPATCH_RUN_IDS, set())


if __name__ == "__main__":
    unittest.main()
