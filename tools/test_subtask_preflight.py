"""Version admission through the hosted native code subtask tool."""
import json
import os
import subprocess
import sys
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from loop import agent_gateway, control, execution_policy, projects, subtasks, workbench as W
from loop.context_inspection import request_owner
from loop.executor_core import ExecutorCore
from loop.filelock import FileLock
from loop.loop import run
from loop.provider import OpenAICompatProvider
from loop.session import Session
from loop.tools import current_call, default_registry, reset_call, set_call
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


class SubtaskPreflightTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.checkout = self.setup_code()
        self.parent = self.t["id"]
        directory = self.sv._resolve_sid(self.parent)
        self.run_id = W.RT.register(directory, os.getpid())["run_id"]
        self.session = Session(directory)
        self.session.task_input = dict(id="verify-calculation", revision=1, kind="new")
        self.session.save(taskInput=self.session.task_input)
        self.budget = directory / "execution-runs" / (self.run_id + ".json")
        W.atomic_json(self.budget, dict(runId=self.run_id,
            config=dict(execution_policy.defaults(), modelCalls=20), usedCalls=0, byRole={}))
        self.addCleanup(self.await_workers)

    def await_workers(self):
        cutoff = time.monotonic() + 15
        for row in subtasks.listing(self.parent):
            worker = subtasks._workers.get(row["id"])
            if worker:
                worker.join(max(0, cutoff - time.monotonic()))
                self.assertFalse(worker.is_alive(), "The fixture's child worker did not settle.")

    def call_context(self, tool):
        return dict(sessionId=self.parent, runId=self.run_id, actionId=uuid.uuid4().hex,
                    tool=tool, role="executor", nativeExecutor=True,
                    logicalTaskId=self.session.task_input["id"], demandRevision=1)

    def dispatch(self, args, validate_live=lambda: None):
        return agent_gateway.dispatch(self.parent, dict(operation="subtask-create",
            context=self.call_context("create_subtask"), args=args), validate_live=validate_live, server=self.sv)

    def inspect(self, **args):
        return agent_gateway.dispatch(self.parent, dict(operation="subtask-status",
            context=self.call_context("inspect_subtasks"), args=args), server=self.sv)

    def enqueue(self, args):
        token = set_call(self.call_context("create_subtask"))
        try:
            return subtasks.create(self.parent, args, self.sv, schedule=False)
        finally:
            reset_call(token)

    def args(self, revision):
        return dict(kind="code", goal="Independently run the arithmetic fixture check.",
                    request_key="bounded-verifier", resource_ids=[self.r["id"]],
                    expected_revision=revision, model_calls=3)

    def passing_draft(self):
        calc = self.checkout / "calc.py"
        calc.write_text(calc.read_text("utf8").replace("a-b", "a+b"), encoding="utf8")
        return W.current_revision(self.ws)

    def install_verifier(self):
        launches = []
        self.sv.PROCS = {}

        def start(directory, _goal, **config):
            resource, = projects.scope(directory.name)["resources"]
            self.assertEqual(config["crew"], "l0")
            self.assertFalse(self.checkout.samefile(resource["path"]))
            process = subprocess.Popen(
                [sys.executable, "-B", "-c",
                 "import json,pathlib,subprocess,sys\n"
                 "run_id = input()\n"
                 "result = subprocess.run([sys.executable,'-B','check.py'],capture_output=True,text=True,timeout=10)\n"
                 "target = pathlib.Path(sys.argv[1])\n"
                 "pending = target.with_suffix('.tmp')\n"
                 "pending.write_text(json.dumps(dict(run_id=run_id,status='failed' if result.returncode else 'success',"
                 "final=(result.stdout or result.stderr).strip())), encoding='utf-8')\n"
                 "pending.replace(target)\n"
                 "sys.exit(result.returncode)\n",
                 str(directory / "session.json")],
                cwd=resource["path"], stdin=subprocess.PIPE, text=True,
            )
            launches.append(directory.name)
            self.sv.PROCS[directory.name] = process
            child_run = W.RT.register(directory, process.pid)["run_id"]
            process.stdin.write(child_run + "\n")
            process.stdin.close()
            return 200, {}

        self.sv._continue = start
        return launches

    def test_file_revision_is_rejected_before_entry_or_reservation(self):
        revision = W.file_read(self.ws, "calc.py")["revision"]
        project_revision = W.git_status(self.ws)["revision"]
        self.assertNotEqual(revision, project_revision)
        threads = set(W.registry()["threads"])
        budget = W.read(self.budget)
        result = self.dispatch(self.args(revision))
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["code"], "revision_conflict")
        self.assertEqual(result["stage"], "admission")
        self.assertFalse(result["queued"])
        self.assertFalse(result["requestKeyBound"])
        self.assertEqual(result["providedRevision"], revision)
        self.assertEqual(result["currentProjectRevision"], project_revision)
        self.assertTrue(result["preflightMs"] >= 0)
        self.assertEqual(subtasks.listing(self.parent), [])
        self.assertEqual(set(W.registry()["threads"]), threads)
        self.assertEqual(W.read(self.budget), budget)

    def test_same_key_correction_launches_one_check_and_reaches_the_model(self):
        project_revision = self.passing_draft()
        file_revision = W.file_read(self.ws, "calc.py")["revision"]
        launches = self.install_verifier()
        registry = default_registry(self.execution_root)
        core = ExecutorCore(self.session, self.execution_root)
        core.install(registry)
        provider = OpenAICompatProvider(base_url="http://127.0.0.1:1/v1", api_key="local-only", model="replay")
        requests, accepted = [], []
        threads = set(W.registry()["threads"])
        initial_budget = W.read(self.budget)

        def hosted(operation, **args):
            context = current_call()

            def dispatch(source):
                return agent_gateway.dispatch(self.parent, dict(operation=operation, context=source, args=args),
                                              server=self.sv)

            if args["expected_revision"] == file_revision:
                return dispatch(context)

            simultaneous = threading.Barrier(2)

            def submit(source):
                simultaneous.wait(timeout=5)
                return dispatch(source)

            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(submit, context)
                duplicate = pool.submit(submit, self.call_context("create_subtask"))
                accepted.extend((first.result(timeout=15), duplicate.result(timeout=15)))
            self.await_workers()
            return accepted[0]

        def on_request(request, should_stop=None):
            messages = json.loads(request.data)["messages"]
            requests.append(messages)
            if len(requests) == 1:
                args = self.args(file_revision)
            elif len(requests) == 2:
                error, = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                self.assertEqual(error["code"], "revision_conflict")
                self.assertFalse(error["queued"])
                self.assertFalse(error["requestKeyBound"])
                self.assertEqual(error["currentProjectRevision"], project_revision)
                self.assertEqual(subtasks.listing(self.parent), [])
                self.assertEqual(set(W.registry()["threads"]), threads)
                self.assertEqual(W.read(self.budget), initial_budget)
                args = self.args(error["currentProjectRevision"])
            else:
                return dict(choices=[dict(message=dict(role="assistant", content="The isolated check passed."),
                                          finish_reason="stop")])
            call = dict(id="create-" + str(len(requests)), type="function",
                        function=dict(name="create_subtask", arguments=json.dumps(args)))
            return dict(choices=[dict(message=dict(role="assistant", tool_calls=[call]), finish_reason="tool_calls")])

        with patch.dict(os.environ, HARNESS_AGENT_URL="http://127.0.0.1/fixture"), \
                patch.object(agent_gateway, "_request", side_effect=hosted), \
                patch.object(provider, "_once", side_effect=on_request), request_owner(self.session, "executor"):
            outcome = run("Verify the arithmetic draft.", provider, registry, lambda: dict(ok=True),
                          session=self.session, executor_only=True, execution_core=core, max_turns=5,
                          max_same=5, parallel_tools=False)

        self.assertEqual(outcome["status"], "success", outcome)
        task, = subtasks.listing(self.parent)
        self.assertEqual([row["task"]["id"] for row in accepted], [task["id"], task["id"]])
        self.assertEqual(set(W.registry()["threads"]) - threads, {task["childId"]})
        self.assertEqual(launches, [task["childId"]])
        self.assertTrue(task["childRunId"])
        self.assertEqual(task["expectedRevision"], project_revision)
        self.assertEqual(task["state"], "completed")
        self.assertEqual(task["result"]["final"], "fixed check passed")
        self.assertEqual(len(requests), 3)
        delivery, = [m["content"] for m in requests[-1]
                     if isinstance(m.get("content"), str) and m["content"].startswith(subtasks._RESULT_MESSAGE)]
        self.assertIn("fixed check passed", delivery)
        self.assertEqual(len(self.session.load()["nativeSubtaskDeliveries"]), 1)
        self.assertEqual(W.read(self.budget)["allocations"], {task["id"]: dict(limit=3, used=0, terminal=True)})

        subtasks.recover(self.sv)
        self.assertEqual(self.dispatch(self.args(project_revision))["task"]["id"], task["id"])
        with self.assertRaises(W.Problem) as changed:
            self.dispatch(dict(self.args(project_revision), goal="Another check"))
        self.assertEqual(changed.exception.code, "request_changed")
        self.assertEqual(launches, [task["childId"]])

    def test_stop_while_waiting_for_project_state_leaves_the_key_unbound(self):
        self.assert_pending_admission_aborts(
            lambda: control.request_stop(self.session.dir, why="Fixture stop"), "cancelled"
        )

    def test_revocation_while_waiting_for_project_state_leaves_the_key_unbound(self):
        self.assert_pending_admission_aborts(
            lambda: self.grant(permission="none", write=False, execute=False, confirm=True), "resource_revoked"
        )

    def assert_pending_admission_aborts(self, interrupt, expected_code):
        args = self.args(W.current_revision(self.ws))
        threads = set(W.registry()["threads"])
        initial_budget = W.read(self.budget)
        waiting = threading.Event()
        transport_checked = False

        def validate_live():
            nonlocal transport_checked
            if transport_checked:
                waiting.set()
            transport_checked = True

        with ThreadPoolExecutor(max_workers=1) as pool:
            with FileLock(W.writer_lock_path(self.checkout)):
                pending = pool.submit(self.dispatch, args, validate_live)
                self.assertTrue(waiting.wait(5))
                interrupt()
                with self.assertRaises(W.Problem) as blocked:
                    pending.result(timeout=10)
        self.assertEqual(blocked.exception.code, expected_code)
        self.assertEqual(subtasks.listing(self.parent), [])
        self.assertEqual(set(W.registry()["threads"]), threads)
        self.assertEqual(W.read(self.budget), initial_budget)

    def test_preflight_accepts_an_authorized_prepared_baseline_after_a_parent_edit(self):
        drafted = self.passing_draft()
        launches = self.install_verifier()
        first = self.dispatch(self.args(drafted))["task"]
        self.await_workers()
        self.assertEqual(subtasks.load(self.parent, first["id"])["state"], "completed")

        calc = self.checkout / "calc.py"
        calc.write_text(calc.read_text("utf8").replace("a+b", "a-b"), encoding="utf8")
        self.assertNotEqual(W.current_revision(self.ws), drafted)
        second = self.dispatch(dict(self.args(drafted), request_key="recheck-isolated-draft"))["task"]
        self.await_workers()
        second = subtasks.load(self.parent, second["id"])
        self.assertTrue(second["snapshot"]["reusedBaseline"])
        self.assertEqual(second["expectedRevision"], drafted)
        self.assertEqual(second["state"], "completed")
        self.assertEqual(second["result"]["final"], "fixed check passed")
        self.assertEqual(launches, [first["childId"], second["childId"]])

    def test_version_lost_after_admission_preserves_the_key_and_reports_no_launch(self):
        old = W.git_status(self.ws)["revision"]
        task = self.enqueue(self.args(old))
        (self.checkout/"calc.py").write_text("def add(a,b):\n    return a+b\n", encoding="utf-8")
        starts = []
        self.sv._continue = lambda *args, **kwargs: starts.append(args) or (200, {})
        subtasks.schedule(self.parent, task["id"], self.sv)
        self.await_workers()
        self.assertEqual(starts, [])
        status = self.inspect(task_id=task["id"])["task"]
        self.assertEqual(status["state"], "blocked")
        failure = status["failure"]
        self.assertEqual((failure["code"], failure["stage"]), ("revision_conflict", "snapshot"))
        self.assertFalse(failure["launchAttempted"])
        self.assertTrue(failure["requestKeyBound"])
        self.assertTrue(failure["retryWithNewKey"])
        self.assertTrue(W.read(self.budget)["allocations"][task["id"]]["terminal"])
        self.assertEqual(self.dispatch(self.args(old))["task"]["id"], task["id"])
        with self.assertRaises(W.Problem) as changed:
            self.dispatch(self.args(W.git_status(self.ws)["revision"]))
        self.assertEqual(changed.exception.code, "request_changed")
        report = subtasks.join(self.session, wait=False)
        self.assertEqual(report["tasks"][0]["failure"], failure)
        self.assertIsNone(report["tasks"][0]["result"])

        launches = self.install_verifier()
        retry = self.dispatch(dict(self.args(W.current_revision(self.ws)), request_key="new-attempt"))["task"]
        self.await_workers()
        self.assertEqual(launches, [retry["childId"]])
        self.assertEqual(subtasks.load(self.parent, retry["id"])["state"], "completed")


if __name__ == "__main__":
    unittest.main()
