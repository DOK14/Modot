"""Regression tests for immediate interrupt (`interrupt_now`), subtask cancellation/settlement,
external CLI `model_request_sent` + exit subtask join, and stale pending-receipt handling.
"""
from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bin import server
from loop import cli_warm_pool, control, operations, parallel_budget as B, subtasks as S, workbench as W
from tools.test_conversations import ConversationFixture


def _load_run_task_module():
    path = Path(__file__).resolve().parent.parent / "bin" / "run-task.py"
    spec = importlib.util.spec_from_file_location("modot_run_task_test", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class InterruptSubtaskLifecycleTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        _, thread = self.call("POST", body={"title": "Interrupt lifecycle"})
        self.sid = thread["id"]
        self.directory = self.sv._resolve_sid(self.sid)
        self.parent_run = uuid.uuid4().hex
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": os.getpid(),
                "identity": W.RT.identity(os.getpid()),
                "phase": "running",
                "policy": "workspace",
                "started_at": time.time(),
                "state": "running",
            },
        )
        self.budget = self.directory / "execution-runs" / (self.parent_run + ".json")
        self.budget.parent.mkdir(parents=True, exist_ok=True)
        W.atomic_json(
            self.budget,
            {
                "runId": self.parent_run,
                "config": {"crew": "l0", "purpose": "execute", "modelCalls": 0},
                "spent": 0,
                "reservations": {},
            },
        )
        self.path = "/api/v2/conversations/threads/" + self.sid + "/send"

    def _seed_subtask(
        self,
        *,
        state: str = "running",
        child_active: bool = False,
        child_status: str | None = None,
        nickname: str = "Syzeae",
        stop_requested: bool = False,
    ) -> dict:
        _, child = self.call("POST", body={"title": f"子任务：{nickname}"})
        child_id = child["id"]
        child_dir = self.sv._resolve_sid(child_id)
        child_run = uuid.uuid4().hex
        ident = uuid.uuid4().hex
        W.change_registry(
            lambda data: data["threads"][child_id].update(
                subtaskOf={"parentId": self.sid, "taskId": ident, "runId": self.parent_run},
                resourceIds=[],
            )
        )
        W.atomic_json(
            child_dir / "runtime.json",
            {
                "run_id": child_run,
                "pid": os.getpid() if child_active else 999999,
                "identity": W.RT.identity(os.getpid()) if child_active else "dead-identity",
                "state": "running" if child_active else "interrupted",
                "phase": "running" if child_active else "finished",
            },
        )
        W.atomic_json(
            child_dir / "session.json",
            {
                "run_id": child_run,
                "status": child_status if child_status is not None else ("running" if child_active else "paused"),
                "why": "stopped",
                "final": "",
                "msgs": [],
            },
        )
        B.reserve(self.budget, ident, 0)
        row = {
            "id": ident,
            "nickname": nickname,
            "parentId": self.sid,
            "parentRunId": self.parent_run,
            "parentGoal": "parent goal",
            "parentPid": os.getpid(),
            "parentIdentity": W.RT.identity(os.getpid()),
            "projectId": None,
            "resources": [],
            "goal": f"subtask goal {nickname}",
            "kind": "report",
            "requestKey": "req-" + ident[:8],
            "specHash": "hash-" + ident[:8],
            "childId": child_id,
            "childRunId": child_run,
            "rootBudget": str(self.budget),
            "budget": {"sourceRunId": self.parent_run, "limit": 0},
            "state": state,
            "reason": "fixture",
            "created": time.time(),
        }
        if stop_requested:
            row["stopRequested"] = True
        S.save(row)
        return row

    def test_interrupt_now_cancels_subtasks_and_aborts_warm_pool(self):
        queued = []
        self.sv._active_proc = lambda _: SimpleNamespace(pid=os.getpid())
        self.sv._queue_pending = lambda *args: (queued.append(args) or True)

        with patch.object(control, "request_stop") as mock_stop, \
             patch.object(cli_warm_pool, "abort_conversation_everywhere") as mock_abort, \
             patch.object(S, "cancel_all") as mock_cancel_all:
            status, res = self.call(
                "POST",
                f"/{self.sid}/send",
                {"text": "立即改方案", "mode": "interrupt_now", "_request_id": "req-int-now"},
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res["queued"])
            self.assertEqual(queued[0][2], "interrupt")
            self.assertTrue(queued[0][3]["interrupt_model"])
            mock_stop.assert_called_once()
            self.assertTrue(mock_stop.call_args.kwargs.get("interrupt_model"))
            mock_abort.assert_called_once_with(self.sid)
            mock_cancel_all.assert_called_once_with(
                self.sid,
                self.sv,
                code="user_interrupt",
                reason="用户立即打断重审",
            )

        # Contrast with steer mode: does not hard-cancel subtasks or abort warm pool immediately.
        queued.clear()
        with patch.object(control, "request_stop") as mock_stop, \
             patch.object(cli_warm_pool, "abort_conversation_everywhere") as mock_abort, \
             patch.object(S, "cancel_all") as mock_cancel_all:
            status, res = self.call(
                "POST",
                f"/{self.sid}/send",
                {"text": "步边界微调", "mode": "steer", "_request_id": "req-steer"},
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res["queued"])
            mock_stop.assert_called_once()
            self.assertFalse(mock_stop.call_args.kwargs.get("interrupt_model"))
            mock_abort.assert_not_called()
            mock_cancel_all.assert_not_called()

    def test_run_pending_waits_for_stopping_subtasks_without_409_or_lock_deadlock(self):
        running_child = self._seed_subtask(state="running", child_active=False, nickname="Syzeae")
        queued_child = self._seed_subtask(state="queued", child_active=False, nickname="Kyriae")

        # Mark parent process dead as if parent run-task.py just exited on interrupt_now.
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": 999999,
                "identity": "dead-parent",
                "state": "interrupted",
                "phase": "finished",
            },
        )

        # Simulate a live _worker thread that holds _workers entry for running_child and
        # needs W._lock to finalize it ~0.2s later — verifying _run_pending does NOT hold W._lock while waiting.
        finish_signal = threading.Event()

        def delayed_worker():
            # Wait until server cancels running_child (sets stopRequested/stopping)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if S.load(self.sid, running_child["id"]).get("stopRequested"):
                    break
                time.sleep(0.02)
            time.sleep(0.15)
            S.finish_task(self.sid, running_child["id"], "cancelled", "已按停止请求退出")
            with W._lock:
                S._workers.pop(running_child["id"], None)
            finish_signal.set()

        t = threading.Thread(target=delayed_worker, daemon=True)
        with W._lock:
            S._workers[running_child["id"]] = t
        t.start()
        self.addCleanup(lambda: S._workers.pop(running_child["id"], None))

        launched = []
        req_id = "req-interrupt-race"
        body = {"text": "新建几个会话开始内部讨论", "mode": "interrupt_now"}
        operations.claim(self.root, req_id, self.path, body)

        def fake_start(directory, text, *args, **kwargs):
            launched.append(text)
            return 200, {"runId": "run-after-interrupt"}

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_queue_after", return_value=True), \
             patch.object(server, "_continue_unlocked", side_effect=fake_start):
            saved = server._save_pending(
                self.directory,
                "interrupt",
                {
                    "text": body["text"],
                    "crew": "l0",
                    "_request_id": req_id,
                    "after_turn": True,
                    "interrupt_model": True,
                    "execution_config": {"crew": "l0", "purpose": "execute"},
                },
                append=True,
            )
            self.assertTrue(saved)
            t0 = time.monotonic()
            server._run_pending(self.directory)
            elapsed = time.monotonic() - t0

        self.assertTrue(finish_signal.wait(2.0))
        self.assertLess(elapsed, 4.0, "must settle quickly without deadlocking on W._lock")
        receipt = operations.get(self.root, req_id)
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt["state"], "completed", receipt)
        self.assertEqual(receipt["response"]["out"]["runId"], "run-after-interrupt")
        self.assertEqual(len(launched), 1)
        self.assertEqual(S.load(self.sid, running_child["id"])["state"], "cancelled")
        self.assertEqual(S.load(self.sid, queued_child["id"])["state"], "cancelled")

    def test_run_pending_settles_dead_unknown_subtask_immediately(self):
        dead_unknown = self._seed_subtask(
            state="unknown", child_active=False, child_status="running", nickname="Orzeri"
        )
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": 999999,
                "identity": "dead-parent",
                "state": "interrupted",
                "phase": "finished",
            },
        )
        req_id = "req-unknown-settle"
        body = {"text": "继续新指令", "mode": "interrupt_now"}
        operations.claim(self.root, req_id, self.path, body)

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_queue_after", return_value=True), \
             patch.object(server, "_continue_unlocked", return_value=(200, {"runId": "run-recovered"})):
            server._save_pending(
                self.directory,
                "interrupt",
                {
                    "text": body["text"],
                    "crew": "l0",
                    "_request_id": req_id,
                    "after_turn": True,
                    "interrupt_model": True,
                    "execution_config": {"crew": "l0", "purpose": "execute"},
                },
                append=True,
            )
            t0 = time.monotonic()
            server._run_pending(self.directory)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5, "dead unknown subtask should settle immediately without burning timeout")
        self.assertEqual(S.load(self.sid, dead_unknown["id"])["state"], "cancelled")
        self.assertEqual(operations.get(self.root, req_id)["state"], "completed")

    def test_run_pending_settles_dead_orphan_stopping_subtask_immediately(self):
        dead_stopping = self._seed_subtask(
            state="stopping", child_active=False, child_status="running", nickname="Zomais", stop_requested=True
        )
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": 999999,
                "identity": "dead-parent",
                "state": "interrupted",
                "phase": "finished",
            },
        )
        req_id = "req-orphan-stopping"
        body = {"text": "改由独立会话讨论", "mode": "interrupt_now"}
        operations.claim(self.root, req_id, self.path, body)

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_queue_after", return_value=True), \
             patch.object(server, "_continue_unlocked", return_value=(200, {"runId": "run-after-orphan"})):
            server._save_pending(
                self.directory,
                "interrupt",
                {
                    "text": body["text"],
                    "crew": "l0",
                    "_request_id": req_id,
                    "after_turn": True,
                    "interrupt_model": True,
                    "execution_config": {"crew": "l0", "purpose": "execute"},
                },
                append=True,
            )
            t0 = time.monotonic()
            server._run_pending(self.directory)
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5, "dead orphan stopping subtask should settle immediately (<1.5s)")
        self.assertEqual(S.load(self.sid, dead_stopping["id"])["state"], "cancelled")
        self.assertEqual(operations.get(self.root, req_id)["state"], "completed")

    def test_run_pending_handles_active_to_exited_toctou_without_409(self):
        running_child = self._seed_subtask(state="running", child_active=False, nickname="Syzeae")
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": 999999,
                "identity": "dead-parent",
                "state": "interrupted",
                "phase": "finished",
            },
        )

        def delayed_worker():
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if S.load(self.sid, running_child["id"]).get("stopRequested"):
                    break
                time.sleep(0.02)
            time.sleep(0.12)
            S.finish_task(self.sid, running_child["id"], "cancelled", "已按停止请求退出")
            with W._lock:
                S._workers.pop(running_child["id"], None)

        t = threading.Thread(target=delayed_worker, daemon=True)
        with W._lock:
            S._workers[running_child["id"]] = t
        t.start()
        self.addCleanup(lambda: S._workers.pop(running_child["id"], None))

        # First _active_proc call (before launch_admission) sees parent still exiting (non-None),
        # second call (inside launch_admission) sees parent exited (None).
        active_calls = [SimpleNamespace(pid=os.getpid()), None, None, None]

        def flaky_active_proc(_):
            return active_calls.pop(0) if active_calls else None

        req_id = "req-toctou-race"
        body = {"text": "打断并开新会话", "mode": "interrupt_now"}
        operations.claim(self.root, req_id, self.path, body)

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", side_effect=flaky_active_proc), \
             patch.object(server, "_queue_after", return_value=True), \
             patch.object(server, "_continue_unlocked", return_value=(200, {"runId": "run-after-toctou"})):
            server._save_pending(
                self.directory,
                "interrupt",
                {
                    "text": body["text"],
                    "crew": "l0",
                    "_request_id": req_id,
                    "after_turn": True,
                    "interrupt_model": True,
                    "execution_config": {"crew": "l0", "purpose": "execute"},
                },
                append=True,
            )
            t0 = time.monotonic()
            server._run_pending(self.directory)
            elapsed = time.monotonic() - t0

        t.join(timeout=2.0)
        self.assertLess(elapsed, 4.0)
        receipt = operations.get(self.root, req_id)
        self.assertEqual(receipt["state"], "completed", receipt)
        self.assertEqual(receipt["response"]["out"]["runId"], "run-after-toctou")
        self.assertEqual(S.load(self.sid, running_child["id"])["state"], "cancelled")

    def test_wait_subtasks_settled_sends_cancel_to_alive_unknown_orphan(self):
        alive_unknown = self._seed_subtask(
            state="unknown", child_active=True, child_status="running", nickname="Vexari"
        )
        child_dir = self.sv._resolve_sid(alive_unknown["childId"])
        self.assertFalse(control.path(child_dir).exists())

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid):
            server._wait_subtasks_settled(self.directory, cancel_ordinary=True, timeout=0.05)

        self.assertTrue(S.load(self.sid, alive_unknown["id"]).get("stopRequested"))
        self.assertTrue(control.path(child_dir).exists())

    def test_worker_queued_loop_cancels_when_parent_stops_behind_two_peers(self):
        # Fill the per-parent concurrency cap (peers == 2) so the 3rd subtask stays in queued loop.
        self._seed_subtask(state="running", child_active=False, nickname="Zomais")
        self._seed_subtask(state="running", child_active=False, nickname="Syzeae")
        queued_stop = self._seed_subtask(state="queued", child_active=False, nickname="Kyriae")

        t = threading.Thread(target=S._worker, args=(self.sid, queued_stop["id"], self.sv), daemon=True)
        with W._lock:
            S._workers[queued_stop["id"]] = t
        t.start()
        time.sleep(0.15)
        self.assertEqual(S.load(self.sid, queued_stop["id"])["state"], "queued")

        control.request_stop(self.directory, why="工作台用户立即插话重审", after_turn=True, interrupt_model=True)
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        settled = S.load(self.sid, queued_stop["id"])
        self.assertEqual(settled["state"], "cancelled")

    def test_worker_queued_loop_cancels_when_parent_owner_lost(self):
        self._seed_subtask(state="running", child_active=False, nickname="Zomais")
        self._seed_subtask(state="running", child_active=False, nickname="Syzeae")
        queued_orphan = self._seed_subtask(state="queued", child_active=False, nickname="Aenair")

        t = threading.Thread(target=S._worker, args=(self.sid, queued_orphan["id"], self.sv), daemon=True)
        with W._lock:
            S._workers[queued_orphan["id"]] = t
        t.start()
        time.sleep(0.15)

        # Parent process exits without writing control.json.
        W.atomic_json(
            self.directory / "runtime.json",
            {
                "run_id": self.parent_run,
                "pid": 999999,
                "identity": "dead-parent",
                "state": "completed",
                "phase": "finished",
            },
        )
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive())
        settled = S.load(self.sid, queued_orphan["id"])
        self.assertEqual(settled["state"], "cancelled")

    def test_worker_pre_start_exception_maps_parent_owner_lost_to_cancelled_and_preserves_blocked(self):
        row_lost = self._seed_subtask(state="queued", child_active=False, nickname="Kyriae")
        with patch.object(S, "_prepare", side_effect=W.Problem("parent_owner_lost", "父轮次已结束", 409)):
            S._worker(self.sid, row_lost["id"], self.sv)
        self.assertEqual(S.load(self.sid, row_lost["id"])["state"], "cancelled")

        row_revoked = self._seed_subtask(state="queued", child_active=False, nickname="Vexari")
        with patch.object(S, "_prepare", side_effect=W.Problem("resource_revoked", "资料授权已移除", 403)):
            S._worker(self.sid, row_revoked["id"], self.sv)
        self.assertEqual(S.load(self.sid, row_revoked["id"])["state"], "blocked")

    def test_external_cli_emits_model_request_sent_and_joins_subtasks_on_stop(self):
        rt_mod = _load_run_task_module()
        out_file = self.directory / "out.md"
        trace_file = self.directory / "trace.jsonl"
        args = SimpleNamespace(
            resume=str(self.directory),
            say="请开启讨论",
            task="",
            policy="full",
            force_lease=True,
            out=str(out_file),
            scope="",
            max_turns=0,
        )
        binding = {"kind": "cli", "engine": "agy", "model": "gemini-4-neon-xhigh", "effort": ""}
        thread = W.registry()["threads"][self.sid]

        seen_sent_before_cli = []

        def fake_run_cli_turn(**kwargs):
            events_path = self.directory / "events.jsonl"
            rows = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            sent = [r for r in rows if r.get("act") == "model_request_sent"]
            seen_sent_before_cli.extend(sent)
            return {
                "ok": False,
                "stopped": True,
                "code": "interrupted",
                "error": "已按你的停止请求终止外部 CLI 进程。",
                "text": "",
                "usage": {},
                "metrics": {},
            }

        join_calls = []

        def fake_join(session, should_stop=None, cancel_pending=False, timeout=None, **kwargs):
            join_calls.append(
                {
                    "run_id": session.run_id,
                    "cancel_pending": cancel_pending,
                    "timeout": timeout,
                }
            )
            return None

        from loop import cli_engines as CE
        created_leases = []
        orig_lease = rt_mod.Lease

        def track_lease(*largs, **lkwargs):
            obj = orig_lease(*largs, **lkwargs)
            created_leases.append(obj)
            return obj

        try:
            with patch.object(CE, "run_cli_turn", side_effect=fake_run_cli_turn), \
                 patch.object(S, "join", side_effect=fake_join), \
                 patch.object(rt_mod, "Lease", side_effect=track_lease), \
                 patch.object(rt_mod, "_post", return_value=None):
                rc = rt_mod._execute_external_cli_engine(
                    args,
                    binding,
                    task_p=None,
                    trace=trace_file,
                    resume_p=self.directory,
                    session_p=None,
                    task="",
                    out=out_file,
                    work_root=self.directory,
                    bound_thread=thread,
                    execution_config=None,
                )
        finally:
            for lease in created_leases:
                try:
                    lease.release()
                except Exception:
                    pass

        self.assertEqual(rc, 1)
        self.assertEqual(len(seen_sent_before_cli), 1, "model_request_sent must be emitted before run_cli_turn")
        ev = seen_sent_before_cli[0]
        self.assertEqual(ev.get("role"), "executor")
        self.assertEqual(ev.get("modelName"), "agy:gemini-4-neon-xhigh")
        self.assertEqual(ev.get("attempt"), 1)
        self.assertTrue(ev.get("snapshot_id"))
        self.assertTrue(ev.get("run_id"))

        self.assertEqual(len(join_calls), 1, "subtasks.join must be called before external CLI runner exits")
        self.assertTrue(join_calls[0]["cancel_pending"])
        self.assertIsNotNone(join_calls[0]["timeout"])
        self.assertGreater(join_calls[0]["timeout"], 0)

    def test_claim_pending_skips_republishing_already_finalized_receipt(self):
        old_id = "op-old-finalized"
        new_id = "op-new-pending"
        operations.claim(self.root, old_id, self.path, {"text": "old"})
        operations.finish(self.root, old_id, 200, {"ok": True, "out": {"runId": "run-old"}}, "completed")
        old_before = operations.get(self.root, old_id)
        self.assertEqual(old_before["state"], "completed")

        # Write leftover claimed + result files from the already-finalized op and a new waiting op.
        W.atomic_json(
            self.directory / server.PENDING_CLAIMED,
            {"version": 1, "kind": "say", "request": {"text": "old", "_request_id": old_id}},
        )
        W.atomic_json(
            self.directory / server.PENDING_RESULT,
            {"ok": True, "code": 200, "out": {"runId": "run-old"}},
        )
        W.atomic_json(
            self.directory / server.PENDING_NAME,
            {"version": 1, "kind": "interrupt", "request": {"text": "new", "_request_id": new_id}},
        )
        time.sleep(0.05)

        with patch.object(server, "ROOT", self.root):
            claimed = server._claim_pending(self.directory)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["request"]["_request_id"], new_id)
        old_after = operations.get(self.root, old_id)
        self.assertEqual(old_after["updated"], old_before["updated"], "finalized operation must not be republished")

        # Crash recovery case: if previous claimed op was still queued/processing, _claim_pending MUST publish it.
        crash_id = "op-crash-uncommitted"
        next_id = "op-after-crash"
        operations.claim(self.root, crash_id, self.path, {"text": "crash"})
        operations.finish(self.root, crash_id, 200, {"queued": True}, "queued")
        W.atomic_json(
            self.directory / server.PENDING_CLAIMED,
            {"version": 1, "kind": "say", "request": {"text": "crash", "_request_id": crash_id}},
        )
        W.atomic_json(
            self.directory / server.PENDING_RESULT,
            {"ok": True, "code": 200, "out": {"runId": "run-crash"}},
        )
        W.atomic_json(
            self.directory / server.PENDING_NAME,
            {"version": 1, "kind": "say", "request": {"text": "next", "_request_id": next_id}},
        )
        with patch.object(server, "ROOT", self.root):
            claimed2 = server._claim_pending(self.directory)
        self.assertIsNotNone(claimed2)
        self.assertEqual(claimed2["request"]["_request_id"], next_id)
        self.assertEqual(operations.get(self.root, crash_id)["state"], "completed")


if __name__ == "__main__":
    unittest.main()
