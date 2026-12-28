"""P0-04 and P0-05 scheduled tasks recovery tests (concurrent handle table safety & force-stop delete guard)."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from pathlib import Path
import threading
import time
from unittest import TestCase
from unittest.mock import patch

from loop import (
    cli_warm_pool,
    media_stream,
    operations,
    permissions,
    runtime as RT,
    scheduled_tasks,
    workbench,
)
from tools.test_conversations import ConversationFixture


SCHED_BASE = "/api/v2/scheduled-tasks"
EVENTS_TRIGGER = "/api/v2/events/trigger"


class _BlockingHandle:
    """Test process handle whose poll() synchronizes with another thread via events."""

    def __init__(self, entered: threading.Event, release: threading.Event, *, exit_code=None):
        self.entered = entered
        self.release = release
        self.exit_code = exit_code
        self.poll_calls = 0

    def poll(self):
        self.poll_calls += 1
        self.entered.set()
        self.release.wait(timeout=5.0)
        return self.exit_code


class _ControllableHandle:
    """Fake process handle whose exit state can be toggled safely across threads."""

    def __init__(self, exit_code=None, *, pid=None):
        self.exit_code = exit_code
        self.pid = pid if pid is not None else os.getpid()
        self.poll_calls = 0
        self.terminated = False
        self.killed = False

    def poll(self):
        self.poll_calls += 1
        return self.exit_code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class P0ScheduledRecoveryTests(ConversationFixture, TestCase):
    def sched(self, method, path="", body=None, query=None):
        return workbench.handle(method, SCHED_BASE + path, query or {}, body or {}, self.sv)

    def create_plan(self, **overrides):
        prof = permissions.default_profile()
        body = {
            "title": "P0 定时恢复计划",
            "instructions": "检查本地状态并汇报",
            "timing": {"frequency": "daily", "time": "09:00", "timezone": "Asia/Shanghai"},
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
            source="scheduled",
            scheduledAt=time.time() - 60,
            missedRunId=None,
            triggeredAt=time.time() - 60,
            startedAt=time.time() - 55,
            endedAt=None,
            conversationId=plan["conversationId"],
            runId="native-run-1",
            activeRunId="native-run-1",
            dispatchReceiptId="schedule_test",
            dispatchState="accepted",
            state="running",
            reasonCode=None,
            reason=None,
            execution=None,
        )
        record.update(fields)
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
                (
                    record["id"],
                    plan["id"],
                    "test:" + record["id"],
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

    def _wait_until(self, predicate, *, timeout=5.0, interval=0.02):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    def _setup_active_plan_with_history(self, title, *, with_queued=False):
        plan = self.create_plan(title=title)
        conv_id = plan["conversationId"]
        conv_dir = self.sv._resolve_sid(conv_id)
        (conv_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "act": "user", "text": "hello scheduled chat"}) + "\n",
            encoding="utf-8",
        )
        RT.register(conv_dir, os.getpid())
        live_run_id = RT.read(conv_dir)["run_id"]
        hist_run = self._insert_run(
            plan,
            runId="hist-done-1",
            activeRunId="hist-done-1",
            state="completed",
            endedAt=time.time() - 120,
        )
        active_run = self._insert_run(
            plan,
            runId=live_run_id,
            activeRunId=live_run_id,
            state="running",
        )
        queued_run = None
        if with_queued:
            queued_run = self._insert_run(
                plan,
                runId=None,
                activeRunId=None,
                dispatchState="queued",
                state="queued",
            )
        return plan, conv_id, conv_dir, active_run, hist_run, queued_run

    # ═══════════════════════════════════════════════════════════════════════
    # P0-04: Concurrent handle registration vs Scheduler._observe / worker
    # ═══════════════════════════════════════════════════════════════════════

    def test_p0_04_barrier_interleaving_alive_exited_and_same_id_replacement(self):
        """P0-04: 2-thread barrier tests for A+B alive, A exited only prunes A, and same-ID mid-observe replacement."""
        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler
        original_dict_id = id(scheduler.handles)

        # Case 1: A alive + B concurrently registered -> no crash/deadlock, both retrievable.
        entered_1 = threading.Event()
        release_1 = threading.Event()
        handle_a1 = _BlockingHandle(entered_1, release_1, exit_code=None)
        handle_b1 = _ControllableHandle(exit_code=None)
        scheduler.register_handle("sched-run-a", handle_a1)

        obs_err, reg_err = [], []

        def run_pair(reg_action):
            obs_err.clear()
            reg_err.clear()

            def obs_fn():
                try:
                    scheduler._observe(False)
                except BaseException as exc:
                    obs_err.append(exc)

            def reg_fn():
                try:
                    reg_action()
                except BaseException as exc:
                    reg_err.append(exc)

            t_obs = threading.Thread(target=obs_fn, name="p0-04-obs", daemon=True)
            t_reg = threading.Thread(target=reg_fn, name="p0-04-reg", daemon=True)
            t_obs.start()
            t_reg.start()
            t_obs.join(timeout=5.0)
            t_reg.join(timeout=5.0)
            self.assertFalse(t_obs.is_alive(), "observer thread deadlocked")
            self.assertFalse(t_reg.is_alive(), "register thread deadlocked")
            if reg_err:
                raise reg_err[0]
            if obs_err:
                raise obs_err[0]

        def reg_case_1():
            try:
                self.assertTrue(entered_1.wait(timeout=5.0))
                scheduler.register_handle("sched-run-b", handle_b1)
            finally:
                release_1.set()

        run_pair(reg_case_1)
        self.assertEqual(id(scheduler.handles), original_dict_id, "handles dict must never be replaced")
        self.assertTrue(scheduler.has_handle("sched-run-a"))
        self.assertTrue(scheduler.has_handle("sched-run-b"))
        self.assertIs(scheduler.get_handle("sched-run-a"), handle_a1)
        self.assertIs(scheduler.get_handle("sched-run-b"), handle_b1)

        # Case 2: A exits during poll while C is concurrently registered -> only A pruned, B & C retained.
        entered_2 = threading.Event()
        release_2 = threading.Event()
        handle_a2 = _BlockingHandle(entered_2, release_2, exit_code=0)
        handle_c = _ControllableHandle(exit_code=None)
        scheduler.register_handle("sched-run-a", handle_a2)

        def reg_case_2():
            try:
                self.assertTrue(entered_2.wait(timeout=5.0))
                scheduler.register_handle("sched-run-c", handle_c)
            finally:
                release_2.set()

        run_pair(reg_case_2)
        self.assertFalse(scheduler.has_handle("sched-run-a"))
        self.assertIsNone(scheduler.get_handle("sched-run-a"))
        self.assertIs(scheduler.get_handle("sched-run-b"), handle_b1)
        self.assertIs(scheduler.get_handle("sched-run-c"), handle_c)

        # Case 3: Same ID replaced mid-observe while old handle returns exited -> new handle MUST be preserved!
        entered_3 = threading.Event()
        release_3 = threading.Event()
        handle_old = _BlockingHandle(entered_3, release_3, exit_code=0)
        handle_new = _ControllableHandle(exit_code=None)
        scheduler.register_handle("sched-run-replace", handle_old)

        def reg_case_3():
            try:
                self.assertTrue(entered_3.wait(timeout=5.0))
                scheduler.register_handle("sched-run-replace", handle_new)
            finally:
                release_3.set()

        run_pair(reg_case_3)
        self.assertEqual(id(scheduler.handles), original_dict_id)
        self.assertTrue(scheduler.has_handle("sched-run-replace"))
        self.assertIs(scheduler.get_handle("sched-run-replace"), handle_new)
        self.assertIs(scheduler.get_handle("sched-run-b"), handle_b1)
        self.assertIs(scheduler.get_handle("sched-run-c"), handle_c)
        # close() on unstarted scheduler must also be clean
        scheduler.close()

    def test_p0_04_real_event_route_and_live_worker_continue_due_plan_and_waiting_timeout(self):
        """P0-04 integration: real event route registers handle concurrently with live worker; worker survives to dispatch due plan & settle expired waiting run."""
        event_plan = self.create_plan(
            title="事件唤醒计划",
            timing={"frequency": "event", "eventTopic": "build.done"},
        )
        due_plan = self.create_plan(title="独立到期定时计划")
        wait_plan = self.create_plan(title="审批超时等待计划")

        # Keep due_plan paused until after the event trigger race, then arm it with a due timestamp
        _, due_plan = self.sched("POST", f"/{due_plan['id']}/enabled", {
            "enabled": False,
            "expectedRevision": due_plan["revision"],
        })

        # Set up wait_plan with an exited waiting run + expired approval in permissions DB
        wait_conv_dir = self.sv._resolve_sid(wait_plan["conversationId"])
        expired_native_id = "native-wait-expired-p004"
        self._write_exited_runtime(
            wait_conv_dir,
            run_id=expired_native_id,
            state="waiting_approval",
            outcome="needs_human",
            checkpoint_status="needs_human",
        )
        wait_sched_run = self._insert_run(
            wait_plan,
            runId=expired_native_id,
            activeRunId=expired_native_id,
            state="waiting",
        )
        permissions.freeze(expired_native_id, wait_plan["conversationId"])
        req_row = {
            "id": "req-p004-expired",
            "runId": expired_native_id,
            "sessionId": wait_plan["conversationId"],
            "action": {"kind": "host-shell", "argv": ["echo", "p004"]},
            "fingerprint": "fp-p004-exp",
            "revision": permissions.default_profile()["revision"],
            "mode": "ask",
            "createdAt": time.time() - 400,
            "expiresAt": time.time() - 10,
            "state": "pending",
            "reason": "等待批准",
            "reviewer": "human",
        }
        with permissions.database() as db:
            db.execute("INSERT INTO requests VALUES(?,?,?)", (req_row["id"], expired_native_id, json.dumps(req_row)))

        self.sv.PROCS = {}
        launched = []
        created_handles = {}

        def fake_continue(directory, text, **options):
            conv_id = directory.name
            fake_pid = os.getpid()
            proc = _ControllableHandle(exit_code=None, pid=fake_pid)
            self.sv.PROCS[conv_id] = proc
            RT.register(directory, fake_pid)
            created_handles[conv_id] = proc
            launched.append((conv_id, text, options))
            return 200, {"pid": fake_pid}

        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler
        entered_prune = threading.Event()
        release_prune = threading.Event()
        blocking_a = _BlockingHandle(entered_prune, release_prune, exit_code=None)
        scheduler.register_handle("preexisting-handle-a", blocking_a)

        with (
            patch.object(scheduled_tasks, "POLL_SECONDS", 0.05),
            patch.object(self.sv, "_continue", side_effect=fake_continue),
        ):
            scheduler.start()
            try:
                self.assertTrue(entered_prune.wait(timeout=5.0), "live worker did not enter _observe handle prune")
                try:
                    # Trigger real event route while worker is blocked inside handle_a.poll()
                    code, resp = workbench.handle(
                        "POST",
                        EVENTS_TRIGGER,
                        {},
                        {
                            "event": "build.done",
                            "eventId": "evt-p004-real-route-1",
                            "planId": event_plan["id"],
                            "source": "ci",
                            "message": "ready",
                        },
                        self.sv,
                    )
                finally:
                    release_prune.set()

                self.assertEqual(code, 200, resp)
                self.assertFalse(resp["deduplicated"])
                self.assertEqual(len(resp["dispatched"]), 1)
                evt_item = resp["dispatched"][0]
                self.assertEqual(evt_item["state"], "running", evt_item)
                self.assertTrue(evt_item.get("runId"))
                self.assertNotIn("error", evt_item)
                evt_sched_run_id = evt_item["scheduledRunId"]

                # Confirm real registration path populated scheduler handle table with matching proc handle
                self.assertIs(
                    scheduler.get_handle(evt_sched_run_id),
                    created_handles[event_plan["conversationId"]],
                )
                self.assertTrue(scheduler.has_handle("preexisting-handle-a"))

                # Let worker complete multiple subsequent rounds and verify it stays alive
                blocking_a.exit_code = 0
                self.assertTrue(
                    self._wait_until(lambda: not scheduler.has_handle("preexisting-handle-a"), timeout=5.0),
                    "worker did not advance to next round and prune exited handle A",
                )
                self.assertTrue(scheduler.worker.is_alive(), "scheduler worker thread died after concurrent event!")
                self.assertIs(
                    scheduler.get_handle(evt_sched_run_id),
                    created_handles[event_plan["conversationId"]],
                )

                # Arm independent due_plan with nextRunAt due now (and >= scheduler.started_at)
                due_ts = int(time.time())
                scheduler.started_at = due_ts - 2
                with scheduled_tasks._database(write=True) as db:
                    cur_due = scheduled_tasks._get_plan(db, due_plan["id"])
                    scheduled_tasks._save_plan(db, dict(cur_due, enabled=True, nextRunAt=due_ts))

                # Verify live worker dispatches due_plan AND settles wait_plan without restart
                def due_plan_running():
                    _, runs_resp = self.sched("GET", f"/{due_plan['id']}/runs")
                    return bool(runs_resp["runs"]) and runs_resp["runs"][0]["state"] == "running"

                self.assertTrue(
                    self._wait_until(due_plan_running, timeout=5.0),
                    f"live worker failed to dispatch subsequent due plan; launched={launched}",
                )
                self.assertTrue(
                    self._wait_until(
                        lambda: self.sched("GET", f"/{wait_plan['id']}/runs/{wait_sched_run['id']}")[1]["state"] == "failed",
                        timeout=5.0,
                    ),
                    "live worker failed to settle expired waiting run",
                )

                _, due_runs = self.sched("GET", f"/{due_plan['id']}/runs")
                self.assertEqual(len(due_runs["runs"]), 1)
                due_run = due_runs["runs"][0]
                self.assertEqual(due_run["source"], "scheduled")
                self.assertEqual(due_run["state"], "running")
                self.assertEqual(due_run["dispatchState"], "accepted")
                self.assertIs(scheduler.get_handle(due_run["id"]), created_handles[due_plan["conversationId"]])

                _, settled_wait = self.sched("GET", f"/{wait_plan['id']}/runs/{wait_sched_run['id']}")
                self.assertEqual(settled_wait["state"], "failed")
                self.assertEqual(settled_wait["reasonCode"], "approval_expired")
                self.assertIsNotNone(settled_wait["endedAt"])
                self.assertTrue(scheduler.worker.is_alive())
            finally:
                release_prune.set()
                scheduler.close()

        self.assertFalse(scheduler.worker.is_alive(), "scheduler.close() must stop worker cleanly")

    def test_p0_04_concurrent_clock_and_event_dedup_overlap_receipt_and_no_unknown(self):
        """P0-04: concurrent clock + event + duplicate eventId preserve dedup, overlap policy, receipts, and never mark unknown."""
        plan = self.create_plan(title="时钟事件并发计划")
        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler
        self.sv.PROCS = {}

        launch_lock = threading.Lock()
        launch_calls = []

        def fake_continue(directory, text, **options):
            with launch_lock:
                fake_pid = os.getpid()
                proc = _ControllableHandle(exit_code=None, pid=fake_pid)
                self.sv.PROCS[directory.name] = proc
                RT.register(directory, fake_pid)
                launch_calls.append((directory.name, text))
                return 200, {"pid": fake_pid}

        # Enqueue a manual/clock run via run-now and simultaneously fire duplicate + distinct events
        code_manual, manual_run = self.sched("POST", f"/{plan['id']}/run-now", {
            "expectedRevision": plan["revision"],
            "requestId": "req-clock-overlap-1",
        })
        self.assertEqual(code_manual, 202, manual_run)
        taken = scheduler._take()
        self.assertEqual(taken["id"], manual_run["id"])

        with patch.object(self.sv, "_continue", side_effect=fake_continue):
            def clock_dispatch():
                with workbench._lock:
                    scheduler._dispatch(taken)

            def event_call(evt_id):
                return workbench.handle(
                    "POST",
                    EVENTS_TRIGGER,
                    {},
                    {"event": "tick.race", "eventId": evt_id, "planId": plan["id"]},
                    self.sv,
                )

            with ThreadPoolExecutor(max_workers=5) as pool:
                f_clock = pool.submit(clock_dispatch)
                f_dup = [pool.submit(event_call, "evt-dup-same-1") for _ in range(3)]
                f_other = pool.submit(event_call, "evt-other-2")
                f_clock.result(timeout=10)
                dup_results = [f.result(timeout=10) for f in f_dup]
                other_result = f_other.result(timeout=10)

        # Only ONE actual process launch should happen for the plan (no duplicate concurrent execution)
        self.assertEqual(len(launch_calls), 1, f"expected single execution, got {launch_calls}")

        # Duplicate eventId: 1 fresh + 2 deduplicated, all HTTP 200
        self.assertTrue(all(code == 200 for code, _ in dup_results), dup_results)
        self.assertEqual(sum(1 for _, body in dup_results if not body["deduplicated"]), 1)
        self.assertEqual(sum(1 for _, body in dup_results if body["deduplicated"]), 2)
        self.assertEqual(other_result[0], 200)

        # Inspect persisted runs: the active run is running/accepted with valid receipt; others are skipped/overlap; NONE unknown!
        _, history = self.sched("GET", f"/{plan['id']}/runs")
        runs = history["runs"]
        self.assertEqual(len(runs), 3, runs)
        states = [r["state"] for r in runs]
        self.assertNotIn("unknown", states, runs)
        self.assertEqual(states.count("running"), 1, runs)
        self.assertEqual(states.count("skipped"), 2, runs)

        active = next(r for r in runs if r["state"] == "running")
        self.assertEqual(active["dispatchState"], "accepted")
        self.assertTrue(scheduler.has_handle(active["id"]))
        receipt = operations.get(workbench.P.data_root(), active["dispatchReceiptId"])
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["response"]["scheduledRunId"], active["id"])
        self.assertEqual(receipt["response"]["conversationId"], plan["conversationId"])
        self.assertEqual(receipt["response"]["runId"], active["runId"])

        for skipped in (r for r in runs if r["state"] == "skipped"):
            self.assertEqual(skipped["reasonCode"], "overlap")
            self.assertEqual(skipped["blockingRunId"], active["id"])

        # Observer pass must keep running state intact and never mark unknown
        scheduler._observe(False)
        _, after_obs = self.sched("GET", f"/{plan['id']}/runs/{active['id']}")
        self.assertEqual(after_obs["state"], "running")
        self.assertEqual(scheduled_tasks._ACTIVE_DISPATCH_RUN_IDS, set())

    # ═══════════════════════════════════════════════════════════════════════
    # P0-05: Force-stop delete fail-closed guard, matrix, retry, and 4 states
    # ═══════════════════════════════════════════════════════════════════════

    def test_delete_after_claiming_dispatcher_exits_without_receipt(self):
        for delete_chat in (False, True):
            with self.subTest(delete_chat=delete_chat):
                plan = self.create_plan()
                path = "/" + plan["id"]
                body = dict(confirm=True, forceStop=True, deleteConversation=delete_chat,
                            expectedRevision=plan["revision"])
                with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                      stdin=subprocess.PIPE) as owner:
                    record = self._insert_run(
                        plan, state="unknown", dispatchState="unknown", activeRunId=None, runId=None,
                        dispatchOwnerPid=owner.pid, dispatchOwnerIdentity=RT.identity(owner.pid),
                        dispatchReceiptId="schedule_" + plan["id"])
                    self.assertTrue(operations.claim(self.root, record["dispatchReceiptId"], "/send", {})[0])
                    self.assertEqual(self.sched("POST", path + "/delete", body)[0], 409)
                    owner.stdin.close()
                    self.assertEqual(owner.wait(timeout=5), 0)
                code, result = self.sched("POST", path + "/delete", body)
                self.assertEqual(code, 200, result)
                self.assertEqual(result["conversationDeleted"], delete_chat)

    def test_delete_in_flight_dispatch_fences_late_senders(self):
        for stage in ("prepared", "before_claim", "claimed"):
            for delete_chat in (False, True):
                with self.subTest(stage=stage, delete_chat=delete_chat):
                    plan = self.create_plan(timing={"frequency": "event", "eventTopic": "delete.test"})
                    path = "/" + plan["id"]
                    body = dict(confirm=True, forceStop=True, deleteConversation=delete_chat,
                                expectedRevision=plan["revision"])
                    arrived, resume = threading.Event(), threading.Event()
                    launches = []
                    obj, method = ((scheduled_tasks.scheduled_execution, "prepare")
                                   if stage == "prepared" else (operations, "claim"))
                    original = getattr(obj, method)

                    def barrier(*args, **kwargs):
                        if stage != "before_claim":
                            result = original(*args, **kwargs)
                        arrived.set()
                        self.assertTrue(resume.wait(10))
                        return original(*args, **kwargs) if stage == "before_claim" else result

                    def launch(directory, text, **options):
                        launches.append(directory)
                        RT.register(directory, os.getpid())
                        return 200, {"pid": os.getpid()}

                    with (patch.object(obj, method, side_effect=barrier),
                          patch.object(self.sv, "_continue", side_effect=launch),
                          ThreadPoolExecutor(max_workers=1) as pool):
                        pending = pool.submit(workbench.handle, "POST", EVENTS_TRIGGER, {},
                                              {"planId": plan["id"], "eventId": plan["id"]}, self.sv)
                        try:
                            self.assertTrue(arrived.wait(10))
                            run = self.sched("GET", path + "/runs")[1]["runs"][0]
                            status, result = self.sched("POST", path + "/delete", body)
                            self.assertEqual(launches, [])
                        finally:
                            resume.set()
                        code, event = pending.result(timeout=10)
                    self.assertEqual(code, 200, event)
                    if stage == "claimed":
                        self.assertEqual((status, result.get("code")), (409, "schedule_active_run"))
                        self.assertFalse(self.sched("GET", path)[1]["enabled"])
                        self.assertEqual(self.sched("GET", path + "/runs/" + run["id"])[0], 200)
                        self.assertEqual(len(launches), 1)
                        self._write_exited_runtime(launches[0], run_id=RT.read(launches[0])["run_id"],
                                                   state="completed", outcome="success", checkpoint_status="success")
                        status, result = self.sched("POST", path + "/delete", body)
                    else:
                        self.assertEqual(launches, [])
                        self.assertIn(event["dispatched"][0]["state"], ("failed", "stopped"))
                        self.assertEqual(operations.get(self.root, run["dispatchReceiptId"])["state"], "not_dispatched")
                    self.assertEqual(status, 200, result)
                    self.assertEqual(result["conversationDeleted"], delete_chat)
                    self.assertEqual(self.sched("GET", path)[0], 404)

    def test_p0_05_force_stop_failure_preserves_plan_history_and_chat_for_both_delete_modes(self):
        """P0-05 row 1 (stub=False & StubbornProc escalation): both deleteConversation=False and True fail closed with 409."""
        for mode in ("stub_false", "stubborn_proc"):
            for delete_conv in (False, True):
                with self.subTest(mode=mode, deleteConversation=delete_conv):
                    plan, conv_id, _, active_run, hist_run, queued_run = self._setup_active_plan_with_history(
                        f"强停失败-{mode}-{delete_conv}",
                        with_queued=True,
                    )
                    stubborn = _ControllableHandle(exit_code=None)
                    self.sv.PROCS = {conv_id: stubborn}

                    if mode == "stub_false":
                        with patch.object(scheduled_tasks, "_force_stop_plan_conversation", return_value=False):
                            code, resp = self.sched("POST", f"/{plan['id']}/delete", {
                                "confirm": True,
                                "expectedRevision": plan["revision"],
                                "forceStop": True,
                                "deleteConversation": delete_conv,
                            })
                    else:
                        with (
                            patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.25),
                            patch.object(
                                workbench,
                                "conversation_route",
                                return_value=(200, {"ok": True, "state": "stopping"}),
                            ),
                        ):
                            code, resp = self.sched("POST", f"/{plan['id']}/delete", {
                                "confirm": True,
                                "expectedRevision": plan["revision"],
                                "forceStop": True,
                                "deleteConversation": delete_conv,
                            })
                        self.assertTrue(stubborn.terminated, "expected terminate escalation")
                        self.assertTrue(stubborn.killed, "expected kill escalation")

                    # Response is 409 / schedule_active_run
                    self.assertEqual((code, resp.get("code")), (409, "schedule_active_run"), resp)

                    # GET plan returns 200, paused (enabled=False, nextRunAt=None)
                    get_code, still_plan = self.sched("GET", f"/{plan['id']}")
                    self.assertEqual(get_code, 200, still_plan)
                    self.assertFalse(still_plan["enabled"])
                    self.assertIsNone(still_plan["nextRunAt"])

                    # History preserved; live running run stays running (NOT falsely marked stopped!), queued settled
                    runs_code, runs_body = self.sched("GET", f"/{plan['id']}/runs")
                    self.assertEqual(runs_code, 200, runs_body)
                    by_id = {row["id"]: row for row in runs_body["runs"]}
                    self.assertEqual(by_id[active_run["id"]]["state"], "running")
                    self.assertEqual(by_id[hist_run["id"]]["state"], "completed")
                    self.assertEqual(by_id[queued_run["id"]]["state"], "stopped")
                    self.assertEqual(by_id[queued_run["id"]]["reasonCode"], "user_stopped")

                    # Conversation still present and still bound to plan
                    thread = workbench.registry()["threads"].get(conv_id)
                    self.assertIsNotNone(thread)
                    self.assertEqual(thread.get("scheduledPlanId"), plan["id"])

                    # No further periodic firing even far in the future
                    scheduler = scheduled_tasks.Scheduler(self.sv)
                    scheduler._claim_due(time.time() + 86400 * 7)
                    _, runs_after_claim = self.sched("GET", f"/{plan['id']}/runs")
                    self.assertEqual(len(runs_after_claim["runs"]), 3)

    def test_p0_05_retry_after_exit_revision_conflict_and_conversation_keep_vs_delete(self):
        """P0-05 rows 2 & 3: after timeout, stale revision conflicts (409 schedule_changed); after exit, retry with latest revision succeeds once for both deleteConversation=False and True."""
        for delete_conv in (False, True):
            with self.subTest(deleteConversation=delete_conv):
                plan, conv_id, conv_dir, active_run, _, _ = self._setup_active_plan_with_history(
                    f"退出后重试-{delete_conv}"
                )
                stubborn = _ControllableHandle(exit_code=None)
                self.sv.PROCS = {conv_id: stubborn}

                # 1. Force-stop times out -> 409, plan paused & preserved
                with (
                    patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.2),
                    patch.object(
                        workbench,
                        "conversation_route",
                        return_value=(200, {"ok": True, "state": "stopping"}),
                    ),
                ):
                    c_fail, e_fail = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan["revision"],
                        "forceStop": True,
                        "deleteConversation": delete_conv,
                    })
                self.assertEqual((c_fail, e_fail.get("code")), (409, "schedule_active_run"))

                # 2. Simulate plan revision advancing (e.g. edited while paused) -> stale revision must fail with 409 schedule_changed
                _, latest_before_edit = self.sched("GET", f"/{plan['id']}")
                self.assertFalse(latest_before_edit["enabled"])
                self.assertIsNone(latest_before_edit["nextRunAt"])
                stale_rev = latest_before_edit["revision"]
                c_edit, edited = self.sched("POST", f"/{plan['id']}", {
                    "title": latest_before_edit["title"] + "-updated",
                    "instructions": latest_before_edit["instructions"],
                    "timing": latest_before_edit["timing"],
                    "target": {"projectId": None},
                    "authority": {"mode": latest_before_edit["authority"]["mode"], "expectedRevision": permissions.default_profile()["revision"]},
                    "enabled": False,
                    "expectedRevision": stale_rev,
                    "confirm": True,
                })
                self.assertEqual(c_edit, 200, edited)
                self.assertEqual(edited["revision"], stale_rev + 1)

                # Now let the process exit cleanly
                stubborn.exit_code = 0
                self._write_exited_runtime(
                    conv_dir,
                    run_id=active_run["activeRunId"],
                    state="interrupted",
                    outcome="paused",
                    checkpoint_status="paused",
                )

                # Stale revision is rejected cleanly without deleting anything
                c_stale, e_stale = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": stale_rev,
                    "forceStop": True,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual((c_stale, e_stale.get("code")), (409, "schedule_changed"))
                self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 200)

                # 3. Retry with latest revision -> succeeds once
                _, refreshed = self.sched("GET", f"/{plan['id']}")
                closed_pools = []
                revoked_streams = []
                with (
                    patch.object(
                        cli_warm_pool,
                        "close_conversation_everywhere",
                        side_effect=lambda cid, graceful=False: closed_pools.append((cid, graceful)),
                    ),
                    patch.object(
                        media_stream,
                        "revoke_conversation",
                        side_effect=lambda cid: revoked_streams.append(cid),
                    ),
                ):
                    c_ok, r_ok = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": refreshed["revision"],
                        "forceStop": True,
                        "deleteConversation": delete_conv,
                    })
                self.assertEqual(c_ok, 200, r_ok)
                self.assertTrue(r_ok["ok"])
                self.assertEqual(r_ok["conversationDeleted"], delete_conv)
                self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 404)
                # Second retry returns 404 (not deleted twice)
                c_again, e_again = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": refreshed["revision"],
                    "forceStop": True,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual((c_again, e_again.get("code")), (404, "schedule_not_found"))

                with scheduled_tasks._database() as db:
                    left_runs = db.execute("SELECT COUNT(*) FROM runs WHERE plan_id=?", (plan["id"],)).fetchone()[0]
                self.assertEqual(left_runs, 0)

                if delete_conv:
                    self.assertNotIn(conv_id, workbench.registry()["threads"])
                    self.assertIn((conv_id, False), closed_pools)
                    self.assertIn(conv_id, revoked_streams)
                else:
                    kept = workbench.registry()["threads"].get(conv_id)
                    self.assertIsNotNone(kept)
                    self.assertNotIn("scheduledPlanId", kept)
                    self.assertFalse(bool(kept.get("archived")))
                    # Preserved chat can still be opened and its events are intact
                    c_chat, chat_detail = self.call("GET", f"/{conv_id}")
                    self.assertEqual(c_chat, 200, chat_detail)
                    self.assertIn("hello scheduled chat", (conv_dir / "events.jsonl").read_text(encoding="utf-8"))

    def test_p0_05_force_stop_false_matrix_active_and_idle_no_extra_force_stop(self):
        """P0-05 row 4: forceStop=False preserves active rejection and idle deletion without invoking _force_stop_plan_conversation."""
        for delete_conv in (False, True):
            with self.subTest(state="active", deleteConversation=delete_conv):
                plan, conv_id, _, _, _, _ = self._setup_active_plan_with_history(f"非强停活跃-{delete_conv}")
                with patch.object(scheduled_tasks, "_force_stop_plan_conversation") as mock_fs:
                    code, err = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan["revision"],
                        "forceStop": False,
                        "deleteConversation": delete_conv,
                    })
                mock_fs.assert_not_called()
                self.assertEqual((code, err.get("code")), (409, "schedule_active_run"))
                _, still = self.sched("GET", f"/{plan['id']}")
                self.assertTrue(still["enabled"], "forceStop=False must not mutate enabled state")
                self.assertEqual(still["nextRunAt"], plan["nextRunAt"])
                self.assertIn(conv_id, workbench.registry()["threads"])

            with self.subTest(state="idle", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"非强停空闲-{delete_conv}")
                conv_id = plan["conversationId"]
                with patch.object(scheduled_tasks, "_force_stop_plan_conversation") as mock_fs:
                    code, res = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan["revision"],
                        "forceStop": False,
                        "deleteConversation": delete_conv,
                    })
                mock_fs.assert_not_called()
                self.assertEqual(code, 200, res)
                self.assertTrue(res["ok"])
                self.assertEqual(res["conversationDeleted"], delete_conv)
                self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 404)
                if delete_conv:
                    self.assertNotIn(conv_id, workbench.registry()["threads"])
                else:
                    self.assertIn(conv_id, workbench.registry()["threads"])
                    self.assertNotIn("scheduledPlanId", workbench.registry()["threads"][conv_id])

    def test_p0_05_all_four_states_running_approval_reply_and_exited_stale_records(self):
        """P0-05: verify running, waiting approval, waiting user reply (live & exited), and exited-process stale records."""
        for delete_conv in (False, True):
            # ── State 2: Waiting approval (live process + pending permission request) ──
            with self.subTest(state="waiting_approval", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"等审批-{delete_conv}")
                conv_id = plan["conversationId"]
                conv_dir = self.sv._resolve_sid(conv_id)
                RT.register(conv_dir, os.getpid())
                live_rid = RT.read(conv_dir)["run_id"]
                permissions.freeze(live_rid, conv_id)
                with permissions.database() as db:
                    db.execute(
                        "INSERT INTO requests VALUES(?,?,?)",
                        (
                            f"req-live-{plan['id']}",
                            live_rid,
                            json.dumps({
                                "id": f"req-live-{plan['id']}",
                                "runId": live_rid,
                                "sessionId": conv_id,
                                "action": {"kind": "host-shell", "argv": ["echo", "wait"]},
                                "fingerprint": "fp-live",
                                "revision": permissions.default_profile()["revision"],
                                "mode": "ask",
                                "createdAt": time.time(),
                                "expiresAt": time.time() + 300,
                                "state": "pending",
                                "reason": "等待批准",
                                "reviewer": "human",
                            }),
                        ),
                    )
                run_rec = self._insert_run(
                    plan,
                    runId=live_rid,
                    activeRunId=live_rid,
                    state="waiting",
                    reasonCode="approval_required",
                    reason="请在关联会话审批",
                )

                # forceStop=False blocks with 409 because process is live
                c0, e0 = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": False,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual((c0, e0.get("code")), (409, "schedule_active_run"))

                # forceStop=True failing preserves plan (paused) and waiting run
                with patch.object(scheduled_tasks, "_force_stop_plan_conversation", return_value=False):
                    c1, e1 = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan["revision"],
                        "forceStop": True,
                        "deleteConversation": delete_conv,
                    })
                self.assertEqual((c1, e1.get("code")), (409, "schedule_active_run"))
                _, p_after = self.sched("GET", f"/{plan['id']}")
                self.assertFalse(p_after["enabled"])
                _, r_after = self.sched("GET", f"/{plan['id']}/runs/{run_rec['id']}")
                self.assertEqual(r_after["state"], "waiting")
                self.assertEqual(r_after["reasonCode"], "approval_required")

                # Once process exits, forceStop=True succeeds
                self._write_exited_runtime(conv_dir, run_id=live_rid, state="interrupted", outcome="paused", checkpoint_status="paused")
                c2, r2 = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": p_after["revision"],
                    "forceStop": True,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual(c2, 200, r2)
                self.assertEqual(r2["conversationDeleted"], delete_conv)

            # ── State 3a: Waiting user reply (exited process, needs_human) -> cleanable with forceStop=False! ──
            with self.subTest(state="waiting_reply_exited", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"等用户回复已退出-{delete_conv}")
                conv_id = plan["conversationId"]
                conv_dir = self.sv._resolve_sid(conv_id)
                self._write_exited_runtime(
                    conv_dir,
                    run_id="reply-wait-exited-1",
                    state="waiting_approval",
                    outcome="needs_human",
                    checkpoint_status="needs_human",
                )
                self._insert_run(
                    plan,
                    runId="reply-wait-exited-1",
                    activeRunId="reply-wait-exited-1",
                    state="waiting",
                    reasonCode="response_required",
                    reason="请在关联会话继续",
                )
                c, res = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": False,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual(c, 200, res)
                self.assertTrue(res["ok"])
                self.assertEqual(res["conversationDeleted"], delete_conv)
                self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 404)

            # ── State 3b: Waiting user reply while process is still live ──
            with self.subTest(state="waiting_reply_live", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"等用户回复活进程-{delete_conv}")
                conv_id = plan["conversationId"]
                conv_dir = self.sv._resolve_sid(conv_id)
                RT.register(conv_dir, os.getpid())
                live_rid = RT.read(conv_dir)["run_id"]
                self._insert_run(
                    plan,
                    runId=live_rid,
                    activeRunId=live_rid,
                    state="waiting",
                    reasonCode="response_required",
                    reason="请在关联会话继续",
                )
                with patch.object(scheduled_tasks, "_force_stop_plan_conversation", return_value=False):
                    c_fail, e_fail = self.sched("POST", f"/{plan['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan["revision"],
                        "forceStop": True,
                        "deleteConversation": delete_conv,
                    })
                self.assertEqual((c_fail, e_fail.get("code")), (409, "schedule_active_run"))
                self.assertEqual(self.sched("GET", f"/{plan['id']}")[0], 200)

                self._write_exited_runtime(conv_dir, run_id=live_rid, state="interrupted", outcome="paused", checkpoint_status="paused")
                c_ok, r_ok = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": True,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual(c_ok, 200, r_ok)
                self.assertEqual(r_ok["conversationDeleted"], delete_conv)

            # ── State 4a: Exited process with stale waiting & unknown records -> cleanable with forceStop=False ──
            with self.subTest(state="exited_stale_waiting_unknown", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"滞留非活跃记录-{delete_conv}")
                conv_dir = self.sv._resolve_sid(plan["conversationId"])
                self._write_exited_runtime(conv_dir, run_id="stale-dead-1", outcome="needs_human", checkpoint_status="needs_human")
                self._insert_run(plan, runId="stale-dead-1", activeRunId="stale-dead-1", state="waiting")
                self._insert_run(plan, runId="stale-dead-2", activeRunId="stale-dead-2", state="unknown")
                c, res = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": False,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual(c, 200, res)
                self.assertEqual(res["conversationDeleted"], delete_conv)

            # ── State 4b: Exited process with stale running record -> forceStop=True cleans immediately ──
            with self.subTest(state="exited_stale_running", deleteConversation=delete_conv):
                plan = self.create_plan(title=f"滞留running记录-{delete_conv}")
                conv_dir = self.sv._resolve_sid(plan["conversationId"])
                self._write_exited_runtime(conv_dir, run_id="stale-run-dead", state="completed", outcome="success", checkpoint_status="success")
                self._insert_run(plan, runId="stale-run-dead", activeRunId="stale-run-dead", state="running")
                c_no_force, e_no_force = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": False,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual((c_no_force, e_no_force.get("code")), (409, "schedule_active_run"))
                c_force, res_force = self.sched("POST", f"/{plan['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": plan["revision"],
                    "forceStop": True,
                    "deleteConversation": delete_conv,
                })
                self.assertEqual(c_force, 200, res_force)
                self.assertEqual(res_force["conversationDeleted"], delete_conv)

    # ═══════════════════════════════════════════════════════════════════════
    # Combined P0-04 + P0-05 End-to-End Integration
    # ═══════════════════════════════════════════════════════════════════════

    def test_combined_p0_04_and_p0_05_live_scheduler_event_wake_force_stop_timeout_and_retry(self):
        """Combined: live scheduler handles concurrent event wake + failed force-stop (deleteConversation=False) + independent due dispatch + clean retry after exit."""
        plan_evt = self.create_plan(
            title="联测事件计划",
            timing={"frequency": "event", "eventTopic": "combo.trigger"},
        )
        plan_clock = self.create_plan(title="联测后续定时计划")
        _, plan_clock = self.sched("POST", f"/{plan_clock['id']}/enabled", {
            "enabled": False,
            "expectedRevision": plan_clock["revision"],
        })

        self.sv.PROCS = {}
        procs_by_conv = {}
        orig_conv_route = workbench.conversation_route

        def fake_continue(directory, text, **options):
            conv_id = directory.name
            proc = _ControllableHandle(exit_code=None, pid=os.getpid())
            self.sv.PROCS[conv_id] = proc
            procs_by_conv[conv_id] = proc
            RT.register(directory, os.getpid())
            (directory / "events.jsonl").write_text(
                json.dumps({"seq": 1, "act": "user", "text": "combined-chat-preserved"}) + "\n",
                encoding="utf-8",
            )
            return 200, {"pid": os.getpid()}

        def intercept_route(method, parts, q, b, sv, **kw):
            if method == "POST" and parts[-1] == "stop":
                return 200, {"ok": True, "state": "stopping"}
            return orig_conv_route(method, parts, q, b, sv, **kw)

        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler
        entered = threading.Event()
        release = threading.Event()
        blocker = _BlockingHandle(entered, release, exit_code=None)
        scheduler.register_handle("combo-blocker", blocker)

        with (
            patch.object(scheduled_tasks, "POLL_SECONDS", 0.05),
            patch.object(scheduled_tasks, "FORCE_STOP_TIMEOUT_SECONDS", 0.25),
            patch.object(self.sv, "_continue", side_effect=fake_continue),
        ):
            scheduler.start()
            try:
                # 1. P0-04: trigger event while worker is inside _observe handle prune
                self.assertTrue(entered.wait(timeout=5.0))
                try:
                    c_evt, r_evt = workbench.handle(
                        "POST",
                        EVENTS_TRIGGER,
                        {},
                        {"event": "combo.trigger", "eventId": "evt-combo-1", "planId": plan_evt["id"]},
                        self.sv,
                    )
                finally:
                    release.set()

                self.assertEqual(c_evt, 200, r_evt)
                evt_sched_run_id = r_evt["dispatched"][0]["scheduledRunId"]
                evt_conv_id = plan_evt["conversationId"]
                evt_proc = procs_by_conv[evt_conv_id]
                self.assertIs(scheduler.get_handle(evt_sched_run_id), evt_proc)
                blocker.exit_code = 0
                self.assertTrue(self._wait_until(lambda: not scheduler.has_handle("combo-blocker"), timeout=5.0))
                self.assertTrue(scheduler.worker.is_alive())

                # 2. P0-05: forceStop=True + deleteConversation=False while evt_proc refuses to exit -> 409, paused, kept
                with patch.object(workbench, "conversation_route", side_effect=intercept_route):
                    c_del1, e_del1 = self.sched("POST", f"/{plan_evt['id']}/delete", {
                        "confirm": True,
                        "expectedRevision": plan_evt["revision"],
                        "forceStop": True,
                        "deleteConversation": False,
                    })
                self.assertEqual((c_del1, e_del1.get("code")), (409, "schedule_active_run"))
                self.assertTrue(evt_proc.terminated)
                self.assertTrue(evt_proc.killed)
                _, paused_evt = self.sched("GET", f"/{plan_evt['id']}")
                self.assertFalse(paused_evt["enabled"])
                self.assertIsNone(paused_evt["nextRunAt"])
                _, evt_run_live = self.sched("GET", f"/{plan_evt['id']}/runs/{evt_sched_run_id}")
                self.assertEqual(evt_run_live["state"], "running")

                # 3. Scheduler worker is STILL alive and dispatches independent due plan_clock
                due_ts = int(time.time())
                scheduler.started_at = due_ts - 2
                with scheduled_tasks._database(write=True) as db:
                    cur = scheduled_tasks._get_plan(db, plan_clock["id"])
                    scheduled_tasks._save_plan(db, dict(cur, enabled=True, nextRunAt=due_ts))
                def clock_plan_running():
                    _, runs_resp = self.sched("GET", f"/{plan_clock['id']}/runs")
                    return bool(runs_resp["runs"]) and runs_resp["runs"][0]["state"] == "running"

                self.assertTrue(
                    self._wait_until(clock_plan_running, timeout=5.0),
                    "live scheduler failed to dispatch independent clock plan",
                )
                _, clock_runs = self.sched("GET", f"/{plan_clock['id']}/runs")
                clock_run_id = clock_runs["runs"][0]["id"]
                self.assertIs(scheduler.get_handle(clock_run_id), procs_by_conv[plan_clock["conversationId"]])

                # 4. Now evt_proc exits -> worker prunes ONLY evt_proc's handle; retry delete succeeds & keeps chat
                evt_proc.exit_code = 0
                evt_conv_dir = self.sv._resolve_sid(evt_conv_id)
                self._write_exited_runtime(
                    evt_conv_dir,
                    run_id=evt_run_live["activeRunId"],
                    state="interrupted",
                    outcome="paused",
                    checkpoint_status="paused",
                )
                self.assertTrue(
                    self._wait_until(lambda: not scheduler.has_handle(evt_sched_run_id), timeout=5.0),
                    "exited event handle was not pruned",
                )
                self.assertTrue(scheduler.has_handle(clock_run_id), "independent clock handle was wrongly pruned")

                _, latest_evt = self.sched("GET", f"/{plan_evt['id']}")
                c_del2, r_del2 = self.sched("POST", f"/{plan_evt['id']}/delete", {
                    "confirm": True,
                    "expectedRevision": latest_evt["revision"],
                    "forceStop": True,
                    "deleteConversation": False,
                })
                self.assertEqual(c_del2, 200, r_del2)
                self.assertTrue(r_del2["ok"])
                self.assertFalse(r_del2["conversationDeleted"])
                self.assertEqual(self.sched("GET", f"/{plan_evt['id']}")[0], 404)
                kept_thread = workbench.registry()["threads"].get(evt_conv_id)
                self.assertIsNotNone(kept_thread)
                self.assertNotIn("scheduledPlanId", kept_thread)
                self.assertIn("combined-chat-preserved", (evt_conv_dir / "events.jsonl").read_text(encoding="utf-8"))
                self.assertTrue(scheduler.worker.is_alive())
            finally:
                release.set()
                scheduler.close()

        self.assertFalse(scheduler.worker.is_alive())
