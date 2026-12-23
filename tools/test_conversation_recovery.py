"""Restart a desktop conversation from its own checkpoint, never a stopped or superseded run."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bin import server
from loop import control, conversation_recovery as recovery, execution_policy, operations, permissions
from loop import project_processes, runtime, tools, workbench as W
from loop.filelock import atomic_json
from loop.session import Session
from tools.test_conversations import ConversationFixture


class ConversationRecovery(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        status, thread = self.call("POST", body={"title": "Recovery", "permissionMode": "ask"})
        self.assertEqual(status, 200, thread)
        self.sid = thread["id"]
        self.directory = self.sv._resolve_sid(self.sid)
        self.launches = []
        # Keep the real send route, launch lock, runtime ownership and disk receipts.
        # Substitute only the child process. No model or installed profile is used.
        backend = patch.multiple(server, ROOT=self.root, RUNS=self.root, PROCS={},
                                 _resolve_sid=self.sv._resolve_sid, _spawn_conversation=self.spawn)
        backend.start()
        self.addCleanup(backend.stop)
        self.sv._active_proc = server._active_proc
        self.sv._continue = server._continue
        self.sv._queue_pending = server._queue_pending
        self.run = self.send("Inspect the report")

    def spawn(self, directory, args, policy, intent, *, stdin=None):
        self.assertEqual(directory, self.directory)
        self.assertEqual(intent["HARNESS_TRACK_CONVERSATION"], "1")
        config = json.loads(args[args.index("--execution-config") + 1])
        run = runtime.register(directory, os.getpid(), policy=policy)["run_id"]
        self.session = Session(directory)
        self.assertEqual(self.session.run_id, run)
        previous = self.session.load()
        if "HARNESS_RESTART_RUN" in intent:
            self.assertIn("--resume", args)
            self.assertEqual(stdin.read(), b"")
            self.assertEqual(intent["HARNESS_RESTART_RUN"], previous["run_id"])
            self.session.restart_run = previous["run_id"]
        else:
            previous = dict(taskInput=dict(id=run, revision=1),
                            msgs=[dict(role="user", content=W.read(directory / "launch-intent.json")["text"])])
        execution_policy.begin(self.session, config, W.recorded_directory(directory, server))
        self.session.save(status="running", msgs=previous["msgs"], taskInput=previous["taskInput"])
        recovery.track(self.session)
        self.launches.append(intent.get("HARNESS_RESTART_RUN"))
        return SimpleNamespace(pid=os.getpid()), run

    def send(self, text):
        code, result = self.call("POST", f"/{self.sid}/send", dict(text=text))
        self.assertEqual(code, 200, result)
        return result["runId"]

    def lose_owner(self):
        # Simulate Windows reusing the PID: the old creation identity is gone.
        row = runtime.read(self.directory)
        atomic_json(self.directory / "runtime.json", dict(row, identity="prior-process"))
        self.assertFalse(runtime.status(self.directory)["active"])

    def reopen(self):
        recovery.recover(server, recovery.candidates(server.RUNS))

    def test_reopen_claims_each_physical_run_once(self):
        execution_policy.consume(self.session, "executor")
        self.lose_owner()
        self.assertEqual(runtime.status(self.directory)["state"], "unknown")
        tickets = recovery.candidates(server.RUNS)
        recovery.recover(server, tickets)
        recovery.recover(server, tickets)
        self.assertEqual(self.launches, [None, self.run])
        self.assertIsNone(W.read(self.directory / "launch-intent.json")["text"])
        second = self.session.run_id
        self.assertNotEqual(second, self.run)
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None, self.run, second])
        self.assertEqual(W.read(self.session.execution_budget)["usedCalls"], 1)

    def test_stop_before_runner_acknowledges_is_not_replayed(self):
        code, result = self.call("POST", f"/{self.sid}/stop")
        self.assertEqual(code, 200, result)
        self.assertEqual(W.read(control.path(self.directory))["target_run_id"], self.run)
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None])
        self.assertTrue(W.read(control.path(self.directory))["stop"])

    def test_paused_or_terminal_checkpoint_wins_before_runtime_settlement(self):
        for status in ("paused", "needs_human", "success", "error", "budget", "stuck"):
            with self.subTest(status=status):
                self.session.save(status=status, waitQuestion=status == "needs_human")
                self.lose_owner()
                before = list(self.launches)
                self.reopen()
                self.assertEqual(self.launches, before)
                self.send("Next task")

    def test_desktop_handoff_waits_for_the_user(self):
        self.session.save(taskInput=dict(id=self.run, suspendedOperation="handoff"))
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None])

    def test_stale_ticket_and_stop_do_not_shadow_a_new_task(self):
        stale = recovery.candidates(server.RUNS)
        self.lose_owner()
        current = self.send("Independent task")
        control.request_stop(self.directory, target_pid=os.getpid(), target_run_id=self.run)
        self.lose_owner()
        recovery.recover(server, stale)
        self.assertEqual(self.launches, [None, None])
        self.reopen()
        self.assertEqual(self.launches, [None, None, current])

    def test_unconfirmed_claim_cannot_start_another_run(self):
        self.assertTrue(server._save_pending(self.directory, "say", {"text": "pending"}))
        self.assertIsNotNone(server._claim_pending(self.directory))
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None])
        self.assertTrue((self.directory / server.PENDING_CLAIMED).exists())

    def queue_followup(self):
        with patch.object(server, "_queue_after", return_value=True):
            code, result = self.call("POST", f"/{self.sid}/send", dict(text="Next request", mode="queued"))
        self.assertEqual(code, 200, result)
        self.assertTrue(result["queued"])

    def test_user_queue_precedes_automatic_recovery(self):
        self.queue_followup()
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None])
        self.assertEqual(len(operations.waiting_inputs(self.directory)), 1)
        server._run_pending(self.directory)
        self.assertEqual(self.launches, [None, None])
        self.assertEqual(W.read(self.directory / "launch-intent.json")["text"], "Next request")

    def test_already_dispatched_followup_keeps_its_own_ticket(self):
        self.queue_followup()
        self.lose_owner()
        server._run_pending(self.directory)
        followup = self.session.run_id
        self.assertTrue(runtime.status(self.directory)["active"])
        self.reopen()
        self.assertEqual(self.launches, [None, None])
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None, None, followup])

    def approval(self, ready, cancelled, resume):
        owner = tools.set_call(dict(runId=self.run, sessionId=self.sid, actionId="inspect", tool="shell"))
        previous = tools.set_stop(cancelled.is_set)

        def observe():
            if permissions.waiting_for_run(self.run):
                ready.set()
                # Hold the original waiter while a replacement host reads the
                # same database, as when the old process can no longer poll.
                resume.wait(10)

        try:
            return permissions.authorize(dict(kind="host-shell", argv=["echo", "test"]), validate_live=observe)
        except W.Problem as error:
            return error.code
        finally:
            tools.set_stop(previous)
            tools.reset_call(owner)

    @contextmanager
    def pending(self):
        ready, cancelled, resume = threading.Event(), threading.Event(), threading.Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            approval = pool.submit(self.approval, ready, cancelled, resume)
            try:
                self.assertTrue(ready.wait(5))
                row = permissions.listing(session=self.sid)[0]
                self.assertEqual(row["state"], "pending")
                yield row, cancelled, resume, approval
            finally:
                cancelled.set()
                resume.set()
                approval.result(timeout=5)

    def test_pending_approval_blocks_recovery_after_crash(self):
        with self.pending():
            self.lose_owner()
            self.reopen()
            self.assertEqual(self.launches, [None])

    def test_shutdown_remembers_pending_approval_before_cancelling_jobs(self):
        with self.pending() as (_, cancelled, resume, approval):
            resume.set()
            job = SimpleNamespace(cancel=cancelled)
            with patch.object(project_processes, "owned_jobs", return_value=[job]):
                status, _ = W._host_lifecycle_route("POST", ["lifecycle"], {}, {"confirm": True}, server)
            self.assertEqual(status, 200)
            self.assertTrue(cancelled.is_set())
            self.assertEqual(approval.result(timeout=5), "approval_revoked")
            self.assertFalse(permissions.waiting_for_run(self.run))
            self.lose_owner()
            self.reopen()
            self.assertEqual(self.launches, [None])

    def test_approval_expiring_while_closed_does_not_authorize_a_restart(self):
        with self.pending() as (row, *_):
            self.lose_owner()
            with patch.object(permissions, "time", SimpleNamespace(time=lambda: row["expiresAt"] + 1)):
                self.assertEqual(permissions.listing(session=self.sid)[0]["state"], "expired")
                self.reopen()
            self.assertEqual(self.launches, [None])

    def test_already_consumed_approval_does_not_block_later_work(self):
        with self.pending() as (row, _, resume, approval):
            status, _ = permissions.route("POST", [row["id"]], dict(decision="allow", fingerprint=row["fingerprint"]))
            self.assertEqual(status, 200)
            resume.set()
            self.assertEqual(approval.result(timeout=5), row["id"])
            self.assertEqual(permissions.listing(session=self.sid)[0]["state"], "consumed")
        self.lose_owner()
        self.reopen()
        self.assertEqual(self.launches, [None, self.run])

    def _seed_ordinary_subtask(self, *, child_status="running", child_active=False, state="unknown", nickname="Orzeri"):
        from loop import subtasks as S

        _, child_thread = self.call("POST", body={"title": "Child " + nickname, "permissionMode": "ask"})
        child_id = child_thread["id"]
        child_dir = self.sv._resolve_sid(child_id)
        child_run = "c" * 31 + ("1" if nickname == "Orzeri" else "2")
        budget = self.directory / "execution-runs" / (self.run + ".json")
        task_id = ("a" * 31 + "1") if nickname == "Orzeri" else ("b" * 31 + "2")
        budget_row = W.read(budget) if budget.exists() else dict(
            runId=self.run, config=execution_policy.defaults(), usedCalls=1, byRole={}, allocations={}
        )
        budget_row.setdefault("allocations", {})[task_id] = dict(limit=2, used=0, terminal=False)
        atomic_json(budget, budget_row)
        row = {
            "id": task_id,
            "nickname": nickname,
            "parentId": self.sid,
            "parentRunId": self.run,
            "childId": child_id,
            "childRunId": child_run,
            "kind": "read",
            "goal": f"Read check for {nickname}",
            "state": state,
            "reason": "无法同时确认进程和所属运行终态；保留记录和额度，不自动重放",
            "rootBudget": str(budget),
            "budget": {"limit": 2},
            "resources": [],
        }
        S.directory(self.sid).mkdir(parents=True, exist_ok=True)
        S.save(row)
        # Seed child runtime + session.json
        if child_active:
            runtime.register(child_dir, os.getpid(), policy="readonly")
            rt = runtime.read(child_dir)
            atomic_json(child_dir / "runtime.json", dict(rt, run_id=child_run, state="running"))
        else:
            atomic_json(
                child_dir / "runtime.json",
                dict(run_id=child_run, pid=os.getpid(), identity="dead-child", phase="running", state="running"),
            )
        atomic_json(
            child_dir / "session.json",
            dict(run_id=child_run, status=child_status, final="CHILD_DONE" if child_status == "success" else ""),
        )
        return row

    def test_reopen_settles_dead_unknown_subtasks_and_resumes_parent(self):
        from loop import subtasks as S

        c1 = self._seed_ordinary_subtask(child_status="running", child_active=False, state="unknown", nickname="Orzeri")
        c2 = self._seed_ordinary_subtask(child_status="success", child_active=False, state="unknown", nickname="Zavaix")
        seen_intents = []
        orig_spawn = self.spawn

        def capture_spawn(directory, args, policy, intent, *, stdin=None):
            seen_intents.append(dict(intent))
            return orig_spawn(directory, args, policy, intent, stdin=stdin)

        self.lose_owner()
        with patch.object(server, "_spawn_conversation", side_effect=capture_spawn):
            self.reopen()
        self.assertEqual(self.launches, [None, self.run])
        # Dead unfinished child is settled as cancelled; finished child keeps its completed result!
        self.assertEqual(S.load(self.sid, c1["id"])["state"], "cancelled")
        self.assertEqual(S.load(self.sid, c2["id"])["state"], "completed")
        self.assertEqual(S.load(self.sid, c2["id"])["result"]["final"], "CHILD_DONE")
        self.assertTrue(seen_intents and "HARNESS_RESTART_INTERRUPTED_SUBTASKS" in seen_intents[-1])
        self.assertIn("Orzeri", seen_intents[-1]["HARNESS_RESTART_INTERRUPTED_SUBTASKS"])

    def test_manual_send_and_resume_not_bricked_by_dead_unknown_subtask(self):
        from loop import subtasks as S

        dead_child = self._seed_ordinary_subtask(child_status="running", child_active=False, state="unknown", nickname="Orzeri")
        self.lose_owner()
        # Even if the automatic ticket was lost, manual POST /resume recovers the interrupted run!
        for t in recovery.candidates(server.RUNS):
            t.unlink(missing_ok=True)
        code, res = self.call("POST", f"/{self.sid}/resume", {})
        self.assertEqual(code, 200, res)
        self.assertEqual(S.load(self.sid, dead_child["id"])["state"], "cancelled")
        self.assertEqual(self.launches, [None, self.run])

        # Manual POST /resume also resumes a paused run cleanly.
        resumed_run = self.session.run_id
        self.session.save(status="paused")
        self.lose_owner()
        code2, res2 = self.call("POST", f"/{self.sid}/resume", {})
        self.assertEqual(code2, 200, res2)
        self.assertEqual(self.launches, [None, self.run, resumed_run])

    def test_manual_send_still_blocks_when_child_process_is_genuinely_alive(self):
        self._seed_ordinary_subtask(child_status="running", child_active=True, state="unknown", nickname="Orzeri")
        self.lose_owner()
        code, res = self.call("POST", f"/{self.sid}/send", dict(text="New request"))
        self.assertEqual(code, 409, res)
        self.assertEqual(res.get("code"), "children_pending")

