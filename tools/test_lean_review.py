"""Native execution progress, check receipts and completion projection."""
import json
import os
from pathlib import Path
import unittest
import uuid
from unittest.mock import patch

from loop import code_service as C, delivery_review as D, execution_completion as E, workbench as W
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


class LeanReviewTests(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.code = self.setup_code()
        W.git(self.ws, ["switch", "-c", "agent/lean"])
        self.session.run_id = uuid.uuid4().hex
        self.session.task_input = dict(id="lean-task", revision=1)
        runtime = patch.dict(os.environ, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(os.sys.executable).parent))
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_unknown_owner_does_not_display_cached_completion_as_still_running(self):
        run_id = self.session.run_id
        self.session.emit("start", task="核对当前任务")
        self.session.emit("run_config", crew="l0",
                          requestedRoles=dict(planner=False, executor=True, reviewer=False))
        self.session.emit("role_phase", role="executor", state="running")
        cached = dict(runId=run_id, completion=dict(
            status="running", label="本轮进行中", completed=[],
            pending=[dict(kind="requirement", id="verify-add", role="executor",
                          state="unverified", text="待核对加法结果")],
        ))
        W.atomic_json(self.session.state_path, dict(run_id=run_id, executorCompletion=cached))
        route = "/" + self.t["id"] + "/progress"

        with patch.object(W.RT, "status", return_value=dict(run_id=run_id, active=True, state="running")):
            status, active = self.call("GET", route)
        self.assertEqual(status, 200, active)
        self.assertEqual(active["completion"]["status"], "running")
        self.assertEqual(active["run"]["roles"]["executor"]["state"], "running")

        with patch.object(W.RT, "status", return_value=dict(run_id=run_id, active=False, state="unknown")):
            status, result = self.call("GET", route)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["run"]["id"], run_id)
        executor = result["run"]["roles"]["executor"]
        self.assertEqual((executor["state"], executor["lastObservedState"]), ("unknown", "running"))
        completion = result["completion"]
        self.assertEqual(completion["status"], "unknown")
        self.assertEqual(completion["facts"]["run"], "运行状态待核对")
        self.assertEqual([(item["id"], item["state"]) for item in completion["pending"]],
                         [("verify-add", "unverified"), ("runtime", "unknown")])
        self.assertEqual(W.read(self.session.state_path)["executorCompletion"], cached)

        new_run = uuid.uuid4().hex
        with patch.object(W.RT, "status", return_value=dict(run_id=new_run, active=True, state="running")):
            status, next_run = self.call("GET", route)
        self.assertEqual(status, 200, next_run)
        self.assertTrue(next_run["currentRunPending"])
        self.assertIsNone(next_run["completion"])

    def _passed_required_check(self):
        from loop import evidence, loop as L
        from loop.provider import MockProvider
        from loop.tools import default_registry
        from loop.policy import Policy
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())["run_id"]
        self.session.save(taskInput=self.session.task_input, run_id=self.session.run_id)
        requirement = D.mutate(self.t["id"], dict(id=uuid.uuid4().hex, operation="requirement", expectedRevision=0,
            required=True, text="加法基础断言", target=dict(kind="code", id=self.r["id"])), self.sv)["record"]
        result = L.run("Check arithmetic", MockProvider([
            dict(tool="run_project_check", args=dict(resource_id=self.r["id"], argv=["python", "-c", "assert 2+3==5"], timeout=20)),
            dict(text="checked")]), default_registry(self.execution_root), lambda _: dict(ok=True),
            session=self.session, max_turns=2, policy=Policy("workspace", root=self.execution_root))
        self.assertEqual(result["status"], "success", result)
        events = [json.loads(s) for s in self.session.events_path.read_text(encoding="utf8").splitlines()]
        action = next(e["action_id"] for e in reversed(events) if e.get("act") == "action" and e.get("tool") == "run_project_check")
        fact = evidence.detail(self.t["id"], action, self.sv)
        target = D.current_target(self.t["id"], dict(kind="code", id=self.r["id"]))
        return requirement, action, fact, target

    def test_required_evidence_binds_original_check_after_resume_and_stales_on_environment_change(self):
        requirement, action, fact, target = self._passed_required_check()
        self.assertTrue(D.historical_check(self.t["id"], fact, target, self.session.task_input))
        self.assertFalse(D.historical_check(self.t["id"], fact, target, dict(id="other", revision=1)))
        from loop.filelock import atomic_json
        saved = W.read(self.session.dir / "session.json")
        atomic_json(self.session.dir / "session.json", dict(saved, run_id=uuid.uuid4().hex))
        path, _ = D.storage(self.t["id"])
        proof = D.mutate(self.t["id"], dict(id=uuid.uuid4().hex, operation="coverage", expectedRevision=D.load(path)["revision"],
            requirementId=requirement["id"], target=target, kind="automatic", actionId=action, note="沿用同任务同版本的原始检查"), self.sv)["record"]
        self.assertEqual(proof["sourceRunId"], fact["runId"])
        self.assertTrue(D.executor_gate(self.session.dir, self.session.task_input)["ok"])
        with patch.object(C, "check_environment", return_value="changed-runtime"):
            self.assertFalse(D.executor_gate(self.session.dir, self.session.task_input)["ok"])

    def _check_delivery_permissions(self, default, chat):
        from loop import permissions, tools

        ident = self.t["id"]
        url = "/api/v2/conversations/threads/" + ident

        def set_mode(mode, session=None):
            path = (url if session else "/api/v2") + "/permissions"
            body = dict(mode=mode, confirm=True, expectedRevision=permissions.profile(session)["revision"])
            status, result = W.handle("POST", path, {}, body, self.sv)
            self.assertEqual(status, 200, result)

        set_mode(default)
        set_mode(chat, ident)
        requirement, action, fact, target = self._passed_required_check()
        query = dict(kind=["code"], target=[self.r["id"]])

        def read():
            status, state = W.handle("GET", url + "/delivery", query, {}, self.sv)
            self.assertEqual(status, 200, state)
            self.assertIsNone(tools.current_call())
            return state

        def record():
            body = dict(id=uuid.uuid4().hex, operation="coverage", expectedRevision=read()["revision"],
                        requirementId=requirement["id"], target=target, kind="automatic",
                        actionId=action, note="核对加法检查")
            status, result = W.handle("POST", url + "/delivery", {}, body, self.sv)
            self.assertEqual(status, 200, result)
            self.assertIsNone(tools.current_call())
            return result["record"]

        def check_status(expected):
            state = read()
            self.assertEqual(state["requirements"][0]["coverage"][0]["status"], expected)
            self.assertEqual(state["gaps"], expected != "passed")

        self.assertNotIn("sourceRunId", record())
        check_status("passed")
        saved = W.read(self.session.state_path)
        W.atomic_json(self.session.state_path, dict(saved, run_id=uuid.uuid4().hex))
        self.assertEqual(record()["sourceRunId"], fact["runId"])
        check_status("passed")
        set_mode(chat)
        check_status("passed")
        set_mode(default, ident)
        check_status("stale")

    def test_delivery_full_chat_with_auto_default(self):
        self._check_delivery_permissions("auto", "full")

    def test_delivery_auto_chat_with_full_default(self):
        self._check_delivery_permissions("full", "auto")

    def test_delivery_tool_keeps_the_scheduled_runs_permission_ceiling(self):
        from loop import permissions, tools

        ident = self.t["id"]
        permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=1), ident)
        full = D._delivery_environment(ident)
        W.change_registry(lambda data: data["threads"][ident].update(
            scheduledRun=dict(authority=dict(mode="auto", sandboxMode="workspace-write"))))
        source = dict(sessionId=ident, runId=uuid.uuid4().hex)
        token = tools.set_call(source)
        try:
            self.assertEqual(permissions.effective_sandbox(), "workspace-write")
            self.assertNotEqual(C.check_environment(), full)
            self.assertEqual(D._delivery_environment(ident), C.check_environment())
            self.assertEqual(tools.current_call(), source)
        finally:
            tools.reset_call(token)


class CompletionProjectionTests(unittest.TestCase):
    def test_exact_missing_requirement_and_original_defect_are_visible(self):
        state = dict(state="running", nativeExecutor=True,
            executorAcceptance=dict(requirements=[dict(id="legacy", text="旧配置兼容", status="unverified")]),
            executorChecks=dict(resources=[dict(resourceId="code", status="incomplete",
                pending=[dict(operationId="bug", text="拒绝无效金额", status="failed")])]))
        result = E.overview(state)
        self.assertEqual(result["status"], "running")
        self.assertTrue(any("旧配置兼容" in item["text"] for item in result["pending"]))
        self.assertTrue(any("拒绝无效金额" in item["text"] for item in result["pending"]))

    def test_terminal_success_and_no_gaps_is_distinct_from_stopped_or_question(self):
        done = dict(state="success", nativeExecutor=True)
        self.assertEqual(E.overview(done)["status"], "completed")
        for state in ("paused", "needs_human", "interrupted"):
            value = E.overview(dict(done, state=state, executorOutcome=dict(status=state, why="等待产品策略")))
            self.assertNotEqual(value["status"], "completed")
            self.assertTrue(value["pending"])


if __name__ == "__main__":
    unittest.main()
