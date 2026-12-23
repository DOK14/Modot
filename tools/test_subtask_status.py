"""Ordinary native child status across the hosted tool and actual model view."""
import json
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from loop import agent_gateway, check_sessions, context_view, control, evidence, projects, subtasks, workbench as W
from loop.context_inspection import request_owner
from loop.context_manager import validate_pairs
from loop.executor_core import ExecutorCore
from loop.loop import run
from loop.tools import current_call, default_registry
from tools import test_agent_code, test_context_modes, test_subtask_delivery
from tools.test_conversations import ConversationFixture


class SubtaskStatusTests(ConversationFixture, unittest.TestCase):
    owner = test_context_modes.ContextModeTests.owner
    finished_child = test_subtask_delivery.SubtaskDeliveryTests.finished_child
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.parent, self.execution_root, self.session, self.provider, _ = self.owner("l0")
        self.session.task_input = dict(id="draft-verification", kind="new", revision=1)
        self.session.save(taskInput=self.session.task_input)

    def child(self, state="running", **fields):
        make = dict(task_input=self.session.task_input)
        run_id = fields.pop("run_id", self.session.run_id)
        make["project_id"] = fields.pop("project_id", None)
        make["resources"] = fields.pop("resources", ())
        row = self.finished_child(self.parent, run_id, **make)
        row.update(fields, state=state)
        if state != "completed":
            row.pop("result", None)
        subtasks.save(row)
        return row

    def inspect(self, validate_live=lambda: None, **args):
        context = dict(sessionId=self.parent, runId=self.session.run_id, actionId=uuid.uuid4().hex,
                       tool="inspect_subtasks", role="executor", nativeExecutor=True,
                       logicalTaskId=self.session.task_input["id"], demandRevision=1)
        return agent_gateway.dispatch(self.parent, dict(operation="subtask-status", context=context,
            args=args), validate_live=validate_live, server=self.sv)

    def settle(self, row, *, state="completed", reason="success"):
        subtasks.save(dict(row, state=state, reason=reason,
            result=dict(runId=row["childRunId"], status="success" if state == "completed" else state,
                        final="DRAFT_CHECK_CONFIRMED")))

    def test_direct_wait_replaces_multiple_immediate_running_samples(self):
        child = self.child()
        for _ in range(2):
            observed = self.inspect(task_id=child["id"])
            self.assertEqual(observed["task"]["state"], "running")
        waiting = threading.Event()
        original = subtasks.load

        def load(parent, ident):
            row = original(parent, ident)
            if threading.current_thread() is not threading.main_thread():
                waiting.set()
            return row

        with patch.object(subtasks, "load", side_effect=load), ThreadPoolExecutor(max_workers=1) as pool:
            begin = time.monotonic()
            future = pool.submit(self.inspect, task_id=child["id"], wait_ms=3000)
            self.assertTrue(waiting.wait(2))
            self.settle(child)
            check_sessions.notify_waiters(self.parent, self.session.run_id)
            observed = future.result(timeout=2)
        self.assertLess(time.monotonic() - begin, 2)
        self.assertEqual(observed["waitReason"], "subtask_ready")
        self.assertEqual(observed["task"]["state"], "completed")
        self.assertEqual(observed["task"]["sourceRevision"], "draft-A")


    def test_wait_separates_timeout_stop_and_parent_deadline(self):
        child = self.child()
        self.assertEqual(self.inspect(task_id=child["id"], wait_ms=10)["waitReason"], "wait_timeout")
        with self.assertRaises(W.Problem) as bound:
            self.inspect(wait_ms=30001)
        self.assertEqual(bound.exception.code, "invalid_arguments")
        with patch.object(control, "benchmark_deadline", return_value=time.monotonic() + .035):
            self.assertEqual(self.inspect(wait_ms=3000)["waitReason"], "run_deadline")

        calls = []
        def stop_after_registration():
            calls.append(True)
            if len(calls) == 2:
                control.request_stop(self.session.dir, after_turn=True)
        self.assertEqual(self.inspect(stop_after_registration, wait_ms=3000)["waitReason"], "stopped")
        self.assertTrue(control.StopWatch(control.path(self.session.dir)).after_turn())

    def test_selection_ignores_other_child_progress_and_recovers_a_missing_hint(self):
        target = self.child(state="queued")
        other = self.child()
        past = self.child(state="completed", run_id="a" * 32)
        probes = [threading.Event() for _ in range(3)]
        original = subtasks.load

        def load(parent, ident):
            row = original(parent, ident)
            if ident == target["id"] and threading.current_thread() is not threading.main_thread():
                if row["state"] == "queued":
                    probes[0].set()
                elif row["state"] == "running":
                    probes[1].set()
                elif row["state"] == "completed":
                    probes[2].set()
            return row

        with patch.object(subtasks, "load", side_effect=load), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(self.inspect, task_id=target["id"], wait_ms=3000)
            self.assertTrue(probes[0].wait(2))
            self.settle(other)
            subtasks.save(dict(target, state="running"))
            check_sessions.notify_waiters(self.parent, self.session.run_id)
            self.assertTrue(probes[1].wait(2))
            self.assertFalse(future.done())
            with patch.object(check_sessions, "notify_waiters"):
                self.settle(target)
            result = future.result(timeout=2)
            self.assertTrue(probes[2].is_set())
        self.assertEqual(result["task"]["id"], target["id"])
        self.assertEqual(result["waitReason"], "subtask_ready")
        observed = self.inspect(wait_ms=3000)
        self.assertEqual(observed["waitReason"], "subtask_ready")
        self.assertEqual({r["id"] for r in observed["tasks"]}, {target["id"], other["id"]})
        self.assertEqual(self.inspect(task_id=past["id"], wait_ms=3000)["waitReason"], "no_pending_subtasks")

    def test_multiple_tasks_wait_past_previously_delivered_siblings(self):
        done, pending = self.child(state="completed"), self.child()
        self.assertEqual(self.inspect(wait_ms=3000)["waitReason"], "subtask_ready")
        self.session.save(nativeSubtaskDeliveries=[subtasks.delivery_id(done)])
        self.assertEqual(self.inspect(wait_ms=10)["waitReason"], "wait_timeout")
        subtasks.save(dict(pending, state="unknown", reason="Owner cannot be confirmed"))
        result = self.inspect(wait_ms=3000)
        self.assertEqual(result["waitReason"], "subtask_ready")
        states = {r["id"]: r["state"] for r in result["tasks"]}
        self.assertEqual(states, {done["id"]: "completed", pending["id"]: "unknown"})

    def run_model(self, answer, *, resume_msgs=None, should_stop=None):
        requests = []
        invocations = []
        registry = default_registry(self.execution_root)
        core = ExecutorCore(self.session, self.execution_root)
        core.install(registry)

        def dispatch(operation, **args):
            invocations.append(dict(operation=operation, args=args))
            return agent_gateway.dispatch(self.parent,
                dict(operation=operation, context=current_call(), args=args), server=self.sv)

        def once(request, should_stop=None):
            body = json.loads(request.data)
            validate_pairs(body["messages"])
            requests.append(body)
            response = answer(len(requests))
            if isinstance(response, dict):
                message = dict(role="assistant", tool_calls=[dict(id="inspect-" + str(len(requests)),
                    type="function", function=dict(name="inspect_subtasks",
                                                  arguments=json.dumps(response)))])
                return dict(choices=[dict(message=message, finish_reason="tool_calls")])
            return dict(choices=[dict(message=dict(role="assistant", content=response), finish_reason="stop")])

        with patch.dict("os.environ", HARNESS_AGENT_URL="http://127.0.0.1/fixture"), \
                patch.object(agent_gateway, "_request", side_effect=dispatch), \
                patch.object(self.provider, "_once", side_effect=once), \
                request_owner(self.session, "executor"):
            result = run("Verify the draft", self.provider, registry, lambda: dict(ok=True),
                         session=self.session, executor_only=True, execution_core=core,
                         max_turns=8, max_same=8, parallel_tools=False, resume_msgs=resume_msgs,
                         should_stop=should_stop)
        return result, requests, invocations

    def test_same_status_reuses_one_full_receipt_in_the_serialized_model_request(self):
        child = self.child(goal="Verify an independent assertion for the current draft " * 5)
        args = dict(task_id=child["id"])

        def answer(at):
            if at == 2:
                subtasks.save(child)  # Timestamp change alone does not change the facts.
            if at == 3:
                self.settle(child, state="failed", reason="Independent verification failed")
            return args if at < 4 else "Report the verified result."

        result, requests, calls = self.run_model(answer)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(calls), 3)
        tools = [m for m in requests[-1]["messages"] if m["role"] == "tool"]
        first, second, changed = [json.loads(m["content"]) for m in tools]
        self.assertEqual(first["statusVersion"], second["statusVersion"])
        self.assertEqual(first["_harnessEvidence"], second["sameAs"])
        self.assertEqual(second["task"], dict(id=child["id"], state="running"))
        self.assertLess(len(tools[1]["content"].encode("utf8")), len(tools[0]["content"].encode("utf8")))
        self.assertNotEqual(first["statusVersion"], changed["statusVersion"])
        self.assertIn("Independent verification failed", changed["task"]["reason"])
        self.assertEqual(changed["task"]["sourceRevision"], "draft-A")
        self.assertTrue(changed["task"]["deliveryId"])
        self.assertNotIn("sameAs", changed)
        self.assertEqual(sum("DRAFT_CHECK_CONFIRMED" in (m.get("content") or "")
                             for m in requests[-1]["messages"]), 1)
        saved = self.session.load()
        self.assertEqual(len(saved["nativeSubtaskDeliveries"]), 1)
        self.assertTrue(all("sameAs" not in m["content"] for m in saved["msgs"] if m["role"] == "tool"))


    def test_wait_delivers_to_the_next_model_request_without_a_check(self):
        child = self.child()
        waiting = threading.Event()
        requests = []
        original = subtasks.load

        def load(parent, ident):
            row = original(parent, ident)
            if (ident == child["id"] and row["state"] == "running"
                    and (current_call() or {}).get("tool") == "inspect_subtasks"):
                waiting.set()
            return row

        def answer(at):
            requests.append(at)
            return dict(task_id=child["id"], wait_ms=3000) if at == 1 else "Verified report."

        with patch.object(subtasks, "load", side_effect=load), ThreadPoolExecutor(max_workers=1) as pool:
            trial = pool.submit(self.run_model, answer)
            try:
                self.assertTrue(waiting.wait(3))
                self.assertEqual(requests, [1])
            finally:
                self.settle(child)
                check_sessions.notify_waiters(self.parent, self.session.run_id)
            result, payloads, calls = trial.result(timeout=5)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(requests, [1, 2])
        self.assertEqual([call["operation"] for call in calls], ["subtask-status"])
        self.assertEqual(len(self.session.load()["nativeSubtaskDeliveries"]), 1)
        self.assertNotIn("DRAFT_CHECK_CONFIRMED", json.dumps(payloads[0]))
        self.assertEqual(json.dumps(payloads[1]).count("DRAFT_CHECK_CONFIRMED"), 1)
        receipt, = [json.loads(m["content"]) for m in payloads[1]["messages"] if m["role"] == "tool"]
        self.assertEqual(receipt["waitReason"], "subtask_ready")

    def test_after_checkpoint_references_the_first_retained_full_receipt(self):
        child = self.child()
        args = dict(task_id=child["id"])

        def answer(at):
            if at == 3:
                source = self.session._context_view_source
                cutoff = next(i for i, m in enumerate(source["messages"]) if m["role"] == "tool") + 1
                W.atomic_json(context_view.summary_path(self.session), dict(
                    sourceCount=cutoff, sourceVersion=context_view.prefix_version(source, cutoff),
                    scope=context_view.scope_key(self.session), text="Work in progress.", toolResults={}))
            if at == 4:
                self.settle(child)
            return args if at < 4 else "Verified report."

        result, requests, _ = self.run_model(answer)
        self.assertEqual(result["status"], "success", result)
        before = [json.loads(m["content"]) for m in requests[2]["messages"] if m["role"] == "tool"]
        self.assertEqual(before[1]["sameAs"], before[0]["_harnessEvidence"])
        tools = [m for m in requests[3]["messages"] if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tools], ["inspect-2", "inspect-3"])
        first, next_one = [json.loads(m["content"]) for m in tools]
        self.assertIn("reason", first["task"])
        self.assertNotIn("sameAs", first)
        self.assertEqual(next_one["sameAs"], first["_harnessEvidence"])
        self.assertNotEqual(first["_harnessEvidence"], before[0]["_harnessEvidence"])

    def test_revoked_status_is_removed_from_view_and_history_reader(self):
        import os

        self.setup_code()
        self.parent = self.t["id"]
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())["run_id"]
        self.session.task_input = dict(id="draft-verification", kind="new", revision=1)
        self.session.save(taskInput=self.session.task_input)
        child = self.child(state="completed", project_id=self.p["id"],
                           resources=projects.scope(self.parent)["resources"], goal="PRIVATE_DRAFT_STATUS")

        def answer(at):
            if at == 2:
                code, _ = self.grant(permission="none", write=False, execute=False, confirm=True)
                self.assertEqual(code, 200)
            return dict(task_id=child["id"]) if at < 3 else "Verified report."

        result, requests, _ = self.run_model(answer)
        self.assertEqual(result["status"], "success", result)
        before, = [json.loads(m["content"]) for m in requests[1]["messages"] if m["role"] == "tool"]
        after, denied = [json.loads(m["content"]) for m in requests[2]["messages"] if m["role"] == "tool"]
        self.assertEqual(before["task"]["goal"], "PRIVATE_DRAFT_STATUS")
        self.assertEqual(after["statusView"], "scope_changed")
        self.assertNotIn("PRIVATE_DRAFT_STATUS", json.dumps(requests[2]))
        self.assertNotIn("DRAFT_CHECK_CONFIRMED", json.dumps(requests[2]))
        self.assertEqual(denied["code"], "scope_changed")
        with self.assertRaises(W.Problem) as revoked:
            evidence.output(self.parent, before["_harnessEvidence"]["actionId"], 0, self.sv)
        self.assertEqual(revoked.exception.code, "resource_denied")


if __name__ == "__main__":
    unittest.main()
