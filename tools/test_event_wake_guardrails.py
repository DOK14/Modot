"""Tests for generic event-wake guardrails, serial per-plan event queuing, run disposition metadata, and lifecycle shutdown compatibility."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from loop import permissions, runtime as RT, scheduled_execution, scheduled_tasks, workbench
from tools.test_conversations import ConversationFixture


SCHED_BASE = "/api/v2/scheduled-tasks"
EVENTS_TRIGGER = "/api/v2/events/trigger"
ALLOWED_STATES = frozenset({
    "queued",
    "dispatching",
    "running",
    "waiting",
    "completed",
    "failed",
    "skipped",
    "cancelled",
    "missed",
    "stopped",
    "unknown",
})


class EventWakeGuardrailsTests(ConversationFixture, TestCase):
    def sched(self, method, path="", body=None, query=None):
        return workbench.handle(method, SCHED_BASE + path, query or {}, body or {}, self.sv)

    def create_event_plan(self, *, title="通用事件处理计划", topic="batch.failed", **overrides):
        prof = permissions.default_profile()
        body = {
            "title": title,
            "instructions": "根据事件载荷先检查状态与目录，再决定只读汇总或显式传参派发。",
            "timing": {"frequency": "event", "eventTopic": topic},
            "target": {"projectId": None},
            "authority": {"mode": prof["mode"], "expectedRevision": prof["revision"]},
            "confirm": True,
        }
        body.update(overrides)
        code, plan = self.sched("POST", body=body)
        self.assertEqual(code, 201, plan)
        return plan

    def _write_exited_runtime(
        self,
        directory,
        *,
        run_id,
        state="completed",
        outcome="success",
        checkpoint_status="success",
        why=None,
    ):
        directory = Path(directory)
        rt_data = {
            "run_id": run_id,
            "pid": 99999999,
            "identity": "dead-proc-id",
            "phase": "finished",
            "state": state,
            "outcome": outcome,
            "started_at": time.time() - 20,
            "finished_at": time.time() - 1,
        }
        (directory / "runtime.json").write_text(json.dumps(rt_data), encoding="utf-8")
        session_data = {
            "run_id": run_id,
            "status": checkpoint_status,
            "taskInput": {"id": run_id},
        }
        if why is not None:
            session_data["why"] = why
        (directory / "session.json").write_text(json.dumps(session_data), encoding="utf-8")

    def _write_ledger(self, directory, ledger):
        (Path(directory) / scheduled_tasks.MCP_CALL_LEDGER_FILENAME).write_text(
            json.dumps(ledger, ensure_ascii=False, indent=1),
            encoding="utf-8",
        )

    def _wait_until(self, predicate, *, timeout=8.0, interval=0.03):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return bool(predicate())

    # ── 1. Structured Event Prompt & Guard Context Persistence (P0-1/2/3) ──

    def test_structured_event_block_and_guard_context_persistence(self):
        plan = self.create_event_plan(title="结构化事件测试计划", topic="batch.failed")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        self.sv.PROCS = {}

        pre_launch_ctx = {}
        sent_texts = []

        def fake_launch(directory, text, **options):
            sent_texts.append(text)
            ctx_file = Path(directory) / scheduled_tasks.EVENT_GUARD_CONTEXT_FILENAME
            self.assertTrue(ctx_file.is_file(), "event-guard-context.json must exist before child run starts")
            pre_launch_ctx.update(json.loads(ctx_file.read_text(encoding="utf-8")))
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        payload = {
            "event": {
                "failureCause": "worker_exit",
                "targetName": "sample-sku-alpha",
            },
            "station": {
                "available": False,
                "error": "upstream worker offline",
                "unclosed": 8,
            },
        }
        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            code, resp = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "batch.failed",
                    "eventId": "evt-guard-ctx-1",
                    "source": "monitor",
                    "planId": plan["id"],
                    "message": "worker exited unexpectedly",
                    "payload": payload,
                },
                self.sv,
            )

        self.assertEqual(code, 200, resp)
        item = resp["dispatched"][0]
        self.assertEqual(item["state"], "running")
        self.assertEqual(len(sent_texts), 1)
        prompt = sent_texts[0]

        # Structured summary lines surfaced BEFORE JSON payload block
        self.assertIn("failureCause: worker_exit", prompt)
        self.assertIn("targetAvailable: false", prompt)
        self.assertIn("statusError: upstream worker offline", prompt)
        self.assertIn("unclosed: 8", prompt)
        self.assertIn("targetName: sample-sku-alpha", prompt)
        self.assertLess(prompt.index("failureCause: worker_exit"), prompt.index("payload:"))
        self.assertLess(prompt.index("targetAvailable: false"), prompt.index("payload:"))

        # Generic [事件驱动执行约束] guidance block present
        self.assertIn("[事件驱动执行约束]", prompt)
        self.assertIn("requestKey", prompt)
        self.assertIn("idempotencyKey", prompt)
        self.assertIn("available=false", prompt)
        self.assertIn("unclosed > 0", prompt)

        # Pre-launch context had scheduledRunId and runId=None
        self.assertEqual(pre_launch_ctx["version"], 1)
        self.assertEqual(pre_launch_ctx["scheduledRunId"], item["scheduledRunId"])
        self.assertIsNone(pre_launch_ctx["runId"])
        self.assertEqual(pre_launch_ctx["event"], "batch.failed")
        self.assertEqual(pre_launch_ctx["eventId"], "evt-guard-ctx-1")
        self.assertEqual(pre_launch_ctx["failureCause"], "worker_exit")
        self.assertIs(pre_launch_ctx["stationAvailable"], False)
        self.assertEqual(pre_launch_ctx["statusError"], "upstream worker offline")
        self.assertEqual(pre_launch_ctx["unclosed"], 8)
        self.assertEqual(pre_launch_ctx["targetName"], "sample-sku-alpha")
        self.assertIsInstance(pre_launch_ctx["writtenAt"], (int, float))

        # Post-launch context bound to active native runId
        post_ctx = json.loads((conv_dir / scheduled_tasks.EVENT_GUARD_CONTEXT_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(post_ctx["scheduledRunId"], item["scheduledRunId"])
        self.assertEqual(post_ctx["runId"], item["runId"])
        self.assertIs(post_ctx["stationAvailable"], False)

        # Top-level payload.failureCause + payload.status shape also supported
        alt_block = scheduled_tasks._format_event_block(
            "[外部事件触发]",
            event="batch.failed",
            event_id="evt-alt-1",
            payload={
                "failureCause": "disk_pressure",
                "status": {"available": True, "unclosed": 3, "error": "disk warn"},
            },
        )
        self.assertIn("failureCause: disk_pressure", alt_block)
        self.assertIn("targetAvailable: true", alt_block)
        self.assertIn("statusError: disk warn", alt_block)
        self.assertIn("unclosed: 3", alt_block)

    def test_failed_event_dispatch_cleans_up_unbound_guard_context(self):
        plan = self.create_event_plan(title="派发失败清理上下文", topic="batch.failed")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        self.sv.PROCS = {}

        def fail_launch(directory, text, **options):
            return 500, {"code": "launch_failed", "error": "simulated error"}

        with patch.object(self.sv, "_continue", side_effect=fail_launch):
            code, resp = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "batch.failed",
                    "eventId": "evt-fail-clean-1",
                    "planId": plan["id"],
                    "payload": {"failureCause": "worker_exit", "station": {"available": False}},
                },
                self.sv,
            )
        self.assertEqual(code, 200, resp)
        self.assertEqual(resp["dispatched"][0]["state"], "failed")
        self.assertFalse((conv_dir / scheduled_tasks.EVENT_GUARD_CONTEXT_FILENAME).exists())

    # ── 2. Same-planId Serial Event Queue + /runs/:id + Backwards Compat (P1-2) ──

    def test_explicit_queued_mode_serializes_same_plan_and_exposes_direct_run_endpoint(self):
        plan_a = self.create_event_plan(title="串行队列计划A", topic="job.serial")
        plan_b = self.create_event_plan(title="并行隔离计划B", topic="job.other")
        conv_a_dir = self.sv._resolve_sid(plan_a["conversationId"])
        self.sv.PROCS = {}

        concurrency_lock = threading.Lock()
        active_on_a = 0
        max_concurrent_on_a = 0
        launch_order = []
        native_run_by_event = {}

        def fake_launch(directory, text, **options):
            nonlocal active_on_a, max_concurrent_on_a
            RT.register(directory, os.getpid())
            native_id = RT.read(directory)["run_id"]
            if directory.name == plan_a["conversationId"]:
                with concurrency_lock:
                    active_on_a += 1
                    max_concurrent_on_a = max(max_concurrent_on_a, active_on_a)
                for candidate in ("evt-ser-1", "evt-ser-2", "evt-ser-3"):
                    if f"eventId: {candidate}" in text:
                        launch_order.append(candidate)
                        native_run_by_event[candidate] = native_id
                        break
            return 200, {"pid": os.getpid()}

        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.SCHEDULED_TASKS = scheduler

        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            # 1) Event 1 starts immediately on Plan A
            c1, r1 = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "job.serial",
                    "eventId": "evt-ser-1",
                    "planId": plan_a["id"],
                    "mode": "queued",
                    "payload": {"station": {"available": True, "unclosed": 1}},
                },
                self.sv,
            )
            self.assertEqual(c1, 200, r1)
            d1 = r1["dispatched"][0]
            self.assertEqual(d1["state"], "running")
            self.assertFalse(d1["queued"])
            run1_id = d1["scheduledRunId"]

            # 2) Event 2 with explicit mode="queued" queues behind Run 1 (does NOT dispatch concurrently)
            c2, r2 = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "job.serial",
                    "eventId": "evt-ser-2",
                    "planId": plan_a["id"],
                    "mode": "queued",
                    "payload": {"failureCause": "concurrency_rejected", "station": {"available": True}},
                },
                self.sv,
            )
            self.assertEqual(c2, 200, r2)
            d2 = r2["dispatched"][0]
            self.assertTrue(d2["queued"])
            self.assertEqual(d2["state"], "queued")
            self.assertEqual(d2["queuedBehindRunId"], run1_id)
            run2_id = d2["scheduledRunId"]

            # 3) Event 3 via broadcast with explicit mode="queued" also queues cleanly in FIFO order
            c3, r3 = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "job.serial",
                    "eventId": "evt-ser-3",
                    "mode": "queued",
                    "payload": {"station": {"available": True}},
                },
                self.sv,
            )
            self.assertEqual(c3, 200, r3)
            d3 = r3["dispatched"][0]
            self.assertTrue(d3["queued"])
            self.assertEqual(d3["state"], "queued")
            self.assertEqual(d3["queuedBehindRunId"], run1_id)
            run3_id = d3["scheduledRunId"]

            # 4) Inspectable via BOTH GET /api/v2/scheduled-tasks/runs/<id> AND /<planId>/runs/<id>
            code_direct, run2_direct = self.sched("GET", f"/runs/{run2_id}")
            code_nested, run2_nested = self.sched("GET", f"/{plan_a['id']}/runs/{run2_id}")
            self.assertEqual(code_direct, 200, run2_direct)
            self.assertEqual(code_nested, 200, run2_nested)
            self.assertEqual(run2_direct["id"], run2_id)
            self.assertEqual(run2_direct["state"], "queued")
            self.assertEqual(run2_direct["queuedBehindRunId"], run1_id)
            self.assertEqual(run2_direct, run2_nested)

            # Nonexistent direct run lookup -> 404
            code_404, err_404 = self.sched("GET", "/runs/does-not-exist")
            self.assertEqual((code_404, err_404["code"]), (404, "schedule_run_not_found"))

            # 5) Duplicate eventId replay returns deduplicated=True + original scheduledRunId
            c2_dup, r2_dup = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "job.serial",
                    "eventId": "evt-ser-2",
                    "planId": plan_a["id"],
                    "mode": "queued",
                },
                self.sv,
            )
            self.assertEqual(c2_dup, 200, r2_dup)
            self.assertTrue(r2_dup["deduplicated"])
            self.assertEqual(r2_dup["dispatched"][0]["scheduledRunId"], run2_id)
            self.assertEqual(r2_dup["dispatched"][0]["queuedBehindRunId"], run1_id)

            # 6) Omitted mode STILL preserves legacy overlap skip (backwards compatibility!)
            c_ov, r_ov = workbench.handle(
                "POST",
                EVENTS_TRIGGER,
                {},
                {
                    "event": "job.serial",
                    "eventId": "evt-omitted-mode-overlap",
                    "planId": plan_a["id"],
                },
                self.sv,
            )
            self.assertEqual(c_ov, 200, r_ov)
            self.assertEqual(r_ov["dispatched"][0]["state"], "skipped")
            self.assertEqual(r_ov["dispatched"][0]["reasonCode"], "overlap")
            c_ov_short, r_ov_short = self.sched(
                "POST",
                f"/{plan_a['id']}/trigger",
                {"eventId": "evt-shortcut-omitted-mode-overlap"},
            )
            self.assertEqual(c_ov_short, 200, r_ov_short)
            self.assertEqual(r_ov_short["dispatched"][0]["state"], "skipped")
            self.assertEqual(r_ov_short["dispatched"][0]["reasonCode"], "overlap")

            # 7) Scheduler._take() NEVER takes Plan A's queued runs while Run 1 is active,
            #    yet DOES pick an independent Plan B queued run (no head-of-line blocking!).
            self.assertIsNone(scheduler._take())
            c_b_q, b_manual = self.sched("POST", f"/{plan_b['id']}/run-now", {
                "expectedRevision": plan_b["revision"],
                "requestId": "manual-plan-b-parallel",
            })
            self.assertEqual(c_b_q, 202, b_manual)
            taken_b = scheduler._take()
            self.assertIsNotNone(taken_b)
            self.assertEqual(taken_b["planId"], plan_b["id"])
            # Plan A's queued runs are STILL blocked while Run 1 is running
            self.assertIsNone(scheduler._take())
            self.assertEqual(launch_order, ["evt-ser-1"])
            self.assertEqual(max_concurrent_on_a, 1)

            # 8) Run 1 completes with a dispatched batch ledger; live Scheduler drains Run 2 -> Run 3 strictly serially!
            run1_native = native_run_by_event["evt-ser-1"]
            self._write_ledger(
                conv_a_dir,
                {
                    "version": 1,
                    "runId": run1_native,
                    "calls": [
                        {
                            "at": time.time(),
                            "server": "mock-ops",
                            "tool": "mock_dispatch",
                            "readonly": False,
                            "ok": True,
                            "blocked": False,
                            "rejectionKind": None,
                            "idempotencyKey": "req-1",
                            "extractedIds": ["job-1"],
                            "extractedBatchIds": ["batch-serial-01"],
                            "statusAvailable": None,
                        }
                    ],
                    "blockedBackpressure": {},
                    "lastStatusAvailable": True,
                },
            )
            with patch.object(scheduled_tasks, "POLL_SECONDS", 0.04):
                scheduler.start()
                try:
                    # Finish Run 1
                    with concurrency_lock:
                        active_on_a -= 1
                    self._write_exited_runtime(conv_a_dir, run_id=run1_native, outcome="success", checkpoint_status="success")

                    # Scheduler settles Run 1 AND automatically dispatches Run 2!
                    self.assertTrue(
                        self._wait_until(
                            lambda: self.sched("GET", f"/runs/{run2_id}")[1]["state"] == "running",
                            timeout=5.0,
                        ),
                        f"Run 2 did not dispatch automatically after Run 1 completed; state={self.sched('GET', f'/runs/{run2_id}')[1]}",
                    )
                    # Run 3 MUST still be queued while Run 2 is running
                    self.assertEqual(self.sched("GET", f"/runs/{run3_id}")[1]["state"], "queued")
                    self.assertEqual(max_concurrent_on_a, 1)

                    # Run 1's persisted disposition survives Run 2 overwriting event-guard-context.json!
                    _, run1_settled = self.sched("GET", f"/runs/{run1_id}")
                    self.assertEqual(run1_settled["state"], "completed")
                    self.assertEqual(run1_settled["disposition"], "dispatched")
                    self.assertEqual(run1_settled["dispatchedBatchIds"], ["batch-serial-01"])

                    # Finish Run 2 -> Scheduler settles Run 2 (wait_slot from failureCause) and dispatches Run 3!
                    run2_native = native_run_by_event["evt-ser-2"]
                    with concurrency_lock:
                        active_on_a -= 1
                    self._write_exited_runtime(conv_a_dir, run_id=run2_native, outcome="success", checkpoint_status="success")

                    self.assertTrue(
                        self._wait_until(
                            lambda: self.sched("GET", f"/runs/{run3_id}")[1]["state"] == "running",
                            timeout=5.0,
                        ),
                        "Run 3 did not dispatch after Run 2 completed",
                    )
                    _, run2_settled = self.sched("GET", f"/runs/{run2_id}")
                    self.assertEqual(run2_settled["state"], "completed")
                    self.assertEqual(run2_settled["disposition"], "wait_slot")
                    self.assertEqual(run2_settled["queuedBehindRunId"], run1_id)

                    # Finish Run 3
                    run3_native = native_run_by_event["evt-ser-3"]
                    with concurrency_lock:
                        active_on_a -= 1
                    self._write_exited_runtime(conv_a_dir, run_id=run3_native, outcome="success", checkpoint_status="success")
                    self.assertTrue(
                        self._wait_until(
                            lambda: self.sched("GET", f"/runs/{run3_id}")[1]["state"] == "completed",
                            timeout=5.0,
                        ),
                    )
                finally:
                    scheduler.close()

        self.assertEqual(launch_order, ["evt-ser-1", "evt-ser-2", "evt-ser-3"])
        self.assertEqual(max_concurrent_on_a, 1)

    def test_per_plan_event_queue_cap_falls_back_to_overlap(self):
        plan = self.create_event_plan(title="队列上限保护计划", topic="cap.test")
        self.sv.PROCS = {}

        def fake_launch(directory, text, **options):
            RT.register(directory, os.getpid())
            return 200, {"pid": os.getpid()}

        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            # Active run 0
            c0, r0 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "cap.test",
                "eventId": "evt-cap-active",
                "planId": plan["id"],
                "mode": "queued",
            }, self.sv)
            self.assertEqual(c0, 200)
            self.assertEqual(r0["dispatched"][0]["state"], "running")
            active_id = r0["dispatched"][0]["scheduledRunId"]

            # Next MAX_QUEUED_EVENTS_PER_PLAN (8) runs enqueue cleanly
            for i in range(scheduled_tasks.MAX_QUEUED_EVENTS_PER_PLAN):
                ci, ri = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                    "event": "cap.test",
                    "eventId": f"evt-cap-q-{i}",
                    "planId": plan["id"],
                    "mode": "queued",
                }, self.sv)
                self.assertEqual(ci, 200, ri)
                self.assertEqual(ri["dispatched"][0]["state"], "queued")
                self.assertEqual(ri["dispatched"][0]["queuedBehindRunId"], active_id)

            # 9th queued event exceeds cap -> falls back to skipped/overlap
            c_over, r_over = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "cap.test",
                "eventId": "evt-cap-overflow",
                "planId": plan["id"],
                "mode": "queued",
            }, self.sv)
            self.assertEqual(c_over, 200, r_over)
            self.assertEqual(r_over["dispatched"][0]["state"], "skipped")
            self.assertEqual(r_over["dispatched"][0]["reasonCode"], "overlap")
            self.assertFalse(r_over["dispatched"][0]["queued"])

    # ── 3. Optional Read-Only Run Outcome Metadata (all 5 dispositions, state enum unchanged) ──

    def test_run_outcome_metadata_all_five_dispositions_and_state_enum_preserved(self):
        plan = self.create_event_plan(title="结果元数据五态验证", topic="outcome.test")
        conv_dir = self.sv._resolve_sid(plan["conversationId"])
        scheduler = scheduled_tasks.Scheduler(self.sv)
        self.sv.PROCS = {}

        def dispatch_and_settle(*, event_id, payload, ledger, runtime_outcome="success", checkpoint_status="success", why=None):
            def fake_launch(directory, text, **options):
                RT.register(directory, os.getpid())
                return 200, {"pid": os.getpid()}

            with patch.object(self.sv, "_continue", side_effect=fake_launch):
                code, resp = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                    "event": "outcome.test",
                    "eventId": event_id,
                    "planId": plan["id"],
                    "payload": payload,
                }, self.sv)
            self.assertEqual(code, 200, resp)
            d = resp["dispatched"][0]
            self.assertEqual(d["state"], "running", d)
            native_run_id = d["runId"]
            sched_run_id = d["scheduledRunId"]

            if ledger is not None:
                self._write_ledger(conv_dir, dict(ledger, runId=native_run_id))
            else:
                lp = conv_dir / scheduled_tasks.MCP_CALL_LEDGER_FILENAME
                if lp.exists():
                    lp.unlink()

            self._write_exited_runtime(
                conv_dir,
                run_id=native_run_id,
                state="completed" if runtime_outcome == "success" else "failed",
                outcome=runtime_outcome,
                checkpoint_status=checkpoint_status,
                why=why,
            )
            scheduler._observe(False)
            c_get, run_rec = self.sched("GET", f"/runs/{sched_run_id}")
            self.assertEqual(c_get, 200, run_rec)
            self.assertIn(run_rec["state"], ALLOWED_STATES)
            return run_rec

        # 1) dispatched
        r_dispatched = dispatch_and_settle(
            event_id="evt-disp-1",
            payload={"station": {"available": True, "unclosed": 0}},
            ledger={
                "version": 1,
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_status",
                        "readonly": True,
                        "ok": True,
                        "blocked": False,
                        "rejectionKind": None,
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": True,
                    },
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_dispatch",
                        "readonly": False,
                        "ok": True,
                        "blocked": False,
                        "rejectionKind": None,
                        "idempotencyKey": "req-disp-1",
                        "extractedIds": ["task-1"],
                        "extractedBatchIds": ["batch-formal-001", "batch-formal-002"],
                        "statusAvailable": None,
                    },
                ],
                "blockedBackpressure": {},
                "lastStatusAvailable": True,
            },
        )
        self.assertEqual(r_dispatched["state"], "completed")
        self.assertEqual(r_dispatched["disposition"], "dispatched")
        self.assertEqual(r_dispatched["dispatchedBatchIds"], ["batch-formal-001", "batch-formal-002"])
        self.assertIn("batch-formal-001", r_dispatched["outcomeSummary"])

        # 2) wait_slot (backpressure rejection + blocked retry)
        r_wait = dispatch_and_settle(
            event_id="evt-wait-1",
            payload={"station": {"available": True, "unclosed": 2}},
            ledger={
                "version": 1,
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_dispatch",
                        "readonly": False,
                        "ok": False,
                        "blocked": False,
                        "rejectionKind": "concurrency_rejected",
                        "idempotencyKey": "req-k1",
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": None,
                    },
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_dispatch",
                        "readonly": False,
                        "ok": False,
                        "blocked": True,
                        "rejectionKind": "mutating_tool_backpressure_blocked",
                        "idempotencyKey": "req-k2",
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": None,
                    },
                ],
                "blockedBackpressure": {
                    "ops:mock_dispatch": {"kind": "concurrency_rejected", "reason": "slot full"}
                },
                "lastStatusAvailable": True,
            },
        )
        self.assertEqual(r_wait["state"], "completed")
        self.assertEqual(r_wait["disposition"], "wait_slot")
        self.assertEqual(r_wait["dispatchedBatchIds"], [])
        self.assertTrue(r_wait["outcomeSummary"])

        # 3) degraded_report (a: lastStatusAvailable=False; b: stationAvailable=False; c: failureCause in degraded set)
        r_deg_a = dispatch_and_settle(
            event_id="evt-deg-a",
            payload={"station": {"available": True}},
            ledger={
                "version": 1,
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_status",
                        "readonly": True,
                        "ok": True,
                        "blocked": False,
                        "rejectionKind": None,
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": False,
                    },
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_alerts",
                        "readonly": True,
                        "ok": True,
                        "blocked": False,
                        "rejectionKind": None,
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": None,
                    },
                ],
                "blockedBackpressure": {},
                "lastStatusAvailable": False,
            },
        )
        self.assertEqual(r_deg_a["state"], "completed")
        self.assertEqual(r_deg_a["disposition"], "degraded_report")
        self.assertEqual(r_deg_a["dispatchedBatchIds"], [])

        r_deg_b = dispatch_and_settle(
            event_id="evt-deg-b",
            payload={"station": {"available": False, "error": "endpoint down"}},
            ledger=None,
        )
        self.assertEqual(r_deg_b["state"], "completed")
        self.assertEqual(r_deg_b["disposition"], "degraded_report")

        for cause in ("product_unregistered", "network_nas_outage", "disk_pressure"):
            r_deg_c = dispatch_and_settle(
                event_id=f"evt-deg-{cause}",
                payload={"event": {"failureCause": cause}, "station": {"available": True}},
                ledger=None,
            )
            self.assertEqual(r_deg_c["state"], "completed")
            self.assertEqual(r_deg_c["disposition"], "degraded_report", cause)

        # 4) no_action (completed with readonly checks only, available=True)
        r_noop = dispatch_and_settle(
            event_id="evt-noop-1",
            payload={"station": {"available": True, "unclosed": 0}},
            ledger={
                "version": 1,
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_status",
                        "readonly": True,
                        "ok": True,
                        "blocked": False,
                        "rejectionKind": None,
                        "extractedIds": [],
                        "extractedBatchIds": [],
                        "statusAvailable": True,
                    }
                ],
                "blockedBackpressure": {},
                "lastStatusAvailable": True,
            },
        )
        self.assertEqual(r_noop["state"], "completed")
        self.assertEqual(r_noop["disposition"], "no_action")
        self.assertEqual(r_noop["dispatchedBatchIds"], [])

        # 5) error (run settled as failed)
        r_err = dispatch_and_settle(
            event_id="evt-err-1",
            payload={"event": {"failureCause": "worker_exit"}, "station": {"available": True}},
            ledger=None,
            runtime_outcome="error",
            checkpoint_status="error",
            why="provider timeout",
        )
        self.assertEqual(r_err["state"], "failed")
        self.assertEqual(r_err["disposition"], "error")
        self.assertEqual(r_err["dispatchedBatchIds"], [])
        self.assertIn("provider timeout", r_err["outcomeSummary"])

        # Mismatched ledger runId must NOT contaminate on-read enrichment
        stale_run_id = "run" + os.urandom(14).hex()
        stale_record = dict(
            id=stale_run_id,
            planId=plan["id"],
            planRevision=plan["revision"],
            plan=plan,
            source="event",
            scheduledAt=None,
            missedRunId=None,
            triggeredAt=time.time() - 50,
            startedAt=time.time() - 45,
            endedAt=time.time() - 40,
            conversationId=plan["conversationId"],
            runId="native-unmatched-999",
            activeRunId="native-unmatched-999",
            dispatchReceiptId="schedule_stale",
            dispatchState="accepted",
            state="completed",
            reasonCode=None,
            reason=None,
            execution=None,
        )
        with scheduled_tasks._database(write=True) as db:
            db.execute(
                "INSERT INTO runs(id,plan_id,trigger_key,state,data) VALUES(?,?,?,?,?)",
                (stale_run_id, plan["id"], "stale:" + stale_run_id, "completed", json.dumps(stale_record)),
            )
        self._write_ledger(
            conv_dir,
            {
                "version": 1,
                "runId": "native-someone-else",
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_dispatch",
                        "readonly": False,
                        "ok": True,
                        "blocked": False,
                        "extractedBatchIds": ["wrong-batch"],
                    }
                ],
                "blockedBackpressure": {},
                "lastStatusAvailable": True,
            },
        )
        c_stale, stale_view = self.sched("GET", f"/runs/{stale_run_id}")
        self.assertEqual(c_stale, 200)
        self.assertEqual(stale_view["disposition"], "no_action")
        self.assertEqual(stale_view["dispatchedBatchIds"], [])

        # On-read enrichment works when terminal run has matching ledger
        self._write_ledger(
            conv_dir,
            {
                "version": 1,
                "runId": "native-unmatched-999",
                "calls": [
                    {
                        "at": time.time(),
                        "server": "ops",
                        "tool": "mock_dispatch",
                        "readonly": False,
                        "ok": True,
                        "blocked": False,
                        "extractedBatchIds": ["batch-read-enrich-1"],
                    }
                ],
                "blockedBackpressure": {},
                "lastStatusAvailable": True,
            },
        )
        c_match, match_view = self.sched("GET", f"/{plan['id']}/runs/{stale_run_id}")
        self.assertEqual(c_match, 200)
        self.assertEqual(match_view["disposition"], "dispatched")
        self.assertEqual(match_view["dispatchedBatchIds"], ["batch-read-enrich-1"])

    # ── 4. Disable -> Re-Enable Immediate Acceptance & 3x3 Independent Authority Matrix ──

    def test_disable_then_reenable_immediately_accepts_new_events(self):
        plan = self.create_event_plan(title="启停即时恢复计划", topic="toggle.immediate")
        self.sv.PROCS = {}
        launched = []

        def fake_launch(directory, text, **options):
            RT.register(directory, os.getpid())
            launched.append(directory.name)
            return 200, {"pid": os.getpid()}

        # Disable plan
        c_off, p_off = self.sched("POST", f"/{plan['id']}/enabled", {
            "enabled": False,
            "expectedRevision": plan["revision"],
        })
        self.assertEqual((c_off, p_off["enabled"]), (200, False))

        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            c_bc1, r_bc1 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "toggle.immediate",
                "eventId": "evt-while-disabled",
            }, self.sv)
        self.assertEqual(c_bc1, 200, r_bc1)
        self.assertEqual(r_bc1["dispatched"], [])
        self.assertEqual(launched, [])

        # Re-enable plan -> immediately accepts new broadcast event
        c_on, p_on = self.sched("POST", f"/{plan['id']}/enabled", {
            "enabled": True,
            "expectedRevision": p_off["revision"],
        })
        self.assertEqual((c_on, p_on["enabled"]), (200, True))

        with patch.object(self.sv, "_continue", side_effect=fake_launch):
            c_bc2, r_bc2 = workbench.handle("POST", EVENTS_TRIGGER, {}, {
                "event": "toggle.immediate",
                "eventId": "evt-after-reenable",
            }, self.sv)
        self.assertEqual(c_bc2, 200, r_bc2)
        self.assertEqual(len(r_bc2["dispatched"]), 1)
        self.assertEqual(r_bc2["dispatched"][0]["targetId"], plan["id"])
        self.assertEqual(r_bc2["dispatched"][0]["state"], "running")
        self.assertEqual(launched, [plan["conversationId"]])

    def test_three_by_three_global_and_plan_independent_authority_matrix(self):
        modes = ("ask", "auto", "full")
        for global_mode in modes:
            prof = permissions.default_profile()
            payload = {"mode": global_mode, "expectedRevision": prof["revision"]}
            if global_mode == "full":
                payload["confirm"] = True
            permissions.change_preset(payload)
            self.assertEqual(permissions.default_profile()["mode"], global_mode)

            for plan_mode in modes:
                with self.subTest(global_mode=global_mode, plan_mode=plan_mode):
                    rev = permissions.default_profile()["revision"]
                    # Non-independent plan exceeding global mode must be rejected 403
                    if permissions.RANK[plan_mode] > permissions.RANK[global_mode]:
                        c_rej, e_rej = self.sched("POST", body={
                            "title": f"reject-{global_mode}-{plan_mode}",
                            "instructions": "test",
                            "timing": {"frequency": "event", "eventTopic": f"mat.rej.{global_mode}.{plan_mode}"},
                            "target": {"projectId": None},
                            "authority": {"mode": plan_mode, "expectedRevision": rev, "write": False, "execute": False},
                            "confirm": True,
                        })
                        self.assertEqual((c_rej, e_rej["code"]), (403, "schedule_authority_exceeded"))

                    # Independent plan always honors plan_mode regardless of global_mode
                    c_ok, plan = self.sched("POST", body={
                        "title": f"indep-{global_mode}-{plan_mode}",
                        "instructions": "test",
                        "timing": {"frequency": "event", "eventTopic": f"mat.ok.{global_mode}.{plan_mode}"},
                        "target": {"projectId": None},
                        "authority": {
                            "mode": plan_mode,
                            "expectedRevision": rev,
                            "write": False,
                            "execute": False,
                            "independent": True,
                        },
                        "confirm": True,
                    })
                    self.assertEqual(c_ok, 201, plan)
                    self.assertEqual(plan["authority"]["mode"], plan_mode)
                    rec = {"id": "run" + os.urandom(14).hex(), "plan": plan}
                    ident, _, _, execution = scheduled_execution.prepare(rec, plan["conversationId"], self.sv)
                    self.assertEqual(execution["authority"]["mode"], plan_mode)
                    if permissions.RANK[plan_mode] > permissions.RANK[global_mode]:
                        self.assertTrue(execution["authority"].get("independent"))
                        self.assertEqual(permissions.profile(ident)["mode"], plan_mode)
                    exec_run_id = f"exec-{global_mode}-{plan_mode}"
                    frozen = permissions.freeze(exec_run_id, ident)
                    self.assertEqual(frozen["mode"], plan_mode)
                    self.assertEqual(frozen["parentCeiling"], plan_mode)
                    with patch(
                        "loop.tools.current_call",
                        return_value={"sessionId": ident, "runId": exec_run_id, "actionId": "act-matrix"},
                    ):
                        self.assertEqual(permissions.effective_mode(), plan_mode)

    # ── 5. /api/v2/lifecycle {action: "shutdown", confirm: true} Compat (P2-1) ──

    def test_lifecycle_action_shutdown_compat_and_confirm_only_preservation(self):
        marked = []
        requested = []

        class FakeServer:
            APP = self.root

            def _mark_shutting_down(self):
                marked.append(1)

            def _request_shutdown(self):
                requested.append(1)
                return True

        sv_fake = FakeServer()

        # 1) Missing confirm: true rejected even when action=="shutdown"
        st_no_confirm, err_no_confirm = workbench.handle(
            "POST", "/api/v2/lifecycle", {}, {"action": "shutdown"}, sv_fake
        )
        self.assertEqual((st_no_confirm, err_no_confirm["code"]), (400, "confirmation"))
        self.assertEqual((marked, requested), ([], []))

        # 2) confirm: true alone MUST NOT shut down the server
        st_only, reply_only = workbench.handle(
            "POST", "/api/v2/lifecycle", {}, {"confirm": True}, sv_fake
        )
        self.assertEqual(st_only, 200, reply_only)
        self.assertEqual((marked, requested), ([], []))
        self.assertNotIn("serverShuttingDown", reply_only)

        # 3) action: "shutdown" + confirm: true triggers graceful server shutdown
        st_action, reply_action = workbench.handle(
            "POST", "/api/v2/lifecycle", {}, {"action": "shutdown", "confirm": True}, sv_fake
        )
        self.assertEqual(st_action, 200, reply_action)
        self.assertEqual((len(marked), len(requested)), (1, 1))
        self.assertIs(reply_action.get("serverShuttingDown"), True)

        # 4) shutdownServer: true + confirm: true continues to trigger graceful server shutdown
        st_flag, reply_flag = workbench.handle(
            "POST", "/api/v2/lifecycle", {}, {"shutdownServer": True, "confirm": True}, sv_fake
        )
        self.assertEqual(st_flag, 200, reply_flag)
        self.assertEqual((len(marked), len(requested)), (2, 2))
        self.assertIs(reply_flag.get("serverShuttingDown"), True)


if __name__ == "__main__":
    import unittest

    unittest.main()
