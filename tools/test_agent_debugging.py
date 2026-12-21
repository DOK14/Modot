"""Agent-owned debugging exercised through the capability service and real DAP."""

import unittest
from tools.test_conversations import ConversationFixture
import tools.test_agent_code as code_fixtures
from loop import workbench as W, projects
from loop.tools import set_call, reset_call


@unittest.skipUnless(
    W.os.name in ("nt", "posix") and W.importlib.util.find_spec("debugpy") is not None,
    "Agent debug requires OS process-family ownership and debugpy",
)
class AgentDebuggingTests(ConversationFixture, unittest.TestCase):
    setup_code = code_fixtures.AgentCodeTests.setup_code
    grant = code_fixtures.AgentCodeTests.grant

    def select_project_code(self, selected):
        projects.set_scope(
            self.t["id"],
            {"projectId": self.p["id"], "resourceIds": [self.r["id"]] if selected else []},
            self.sv,
        )
        projects.snapshot(self.t["id"])

    def test_real_breakpoint_variables_evaluation_and_revoked_cleanup(self):
        from loop import debugging

        path = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/debug"])
        (path / "debug.py").write_text(
            "password = {'inner': 'fixture-secret'}; bulk = {str(i): 'x'*5000 for i in range(40)}\nvalue = 41\nvalue += 1\nprint(value)\n"
        )
        token = set_call(
            dict(
                sessionId=self.t["id"],
                runId="debug-run",
                actionId="start",
                tool="start_python_debug",
            )
        )
        try:
            result = debugging.invoke(
                self.execution_root,
                "debug-start",
                resource_id=self.r["id"],
                program="debug.py",
                lines=[3],
                expected_revision=W.current_revision(self.ws),
            )
            self.assertTrue(result["ok"], result)
            value = result["debugger"]
            self.addCleanup(lambda: debugging.stop(self.t["id"], value["id"]))
            self.assertEqual(value["state"], "stopped")
            self.assertEqual(value["stack"][0]["line"], 3)
            args = dict(resource_id=self.r["id"], debugger_id=value["id"])
            scopes = debugging.invoke(
                self.execution_root,
                "debug-query",
                **args,
                view="scopes",
                reference=value["stack"][0]["id"],
            )
            self.assertTrue(scopes["ok"], scopes)
            ref = scopes["result"]["scopes"][0]["variablesReference"]
            variables = debugging.invoke(
                self.execution_root,
                "debug-query",
                **args,
                view="variables",
                reference=ref,
            )
            self.assertNotIn("fixture-secret", str(variables))
            bulk_ref = next(
                v for v in variables["result"]["variables"] if v["name"] == "bulk"
            )["variablesReference"]
            large = debugging.invoke(
                self.execution_root,
                "debug-query",
                **args,
                view="variables",
                reference=bulk_ref,
            )
            self.assertTrue(large["result"]["truncated"], large)
            import json

            self.assertLess(len(json.dumps(large).encode()), 256 * 1024)
            smaller = debugging.invoke(
                self.execution_root,
                "debug-query",
                **args,
                view="variables",
                reference=bulk_ref,
                count=1,
            )
            self.assertEqual(len(smaller["result"]["variables"]), 1)
            self.assertEqual(
                next(
                    v
                    for v in variables["result"]["variables"]
                    if v["name"] == "password"
                )["variablesReference"],
                0,
            )
            secret = debugging.invoke(
                self.execution_root,
                "debug-evaluate",
                **args,
                expression="password",
                frame_id=value["stack"][0]["id"],
            )
            self.assertTrue(secret["ok"], secret)
            self.assertNotIn("fixture-secret", str(secret))
            self.assertTrue(
                any(
                    v["name"] == "value" and v["value"] == "41"
                    for v in variables["result"]["variables"]
                ),
                variables,
            )
            evaluated = debugging.invoke(
                self.execution_root,
                "debug-evaluate",
                **args,
                expression="value + 1",
                frame_id=value["stack"][0]["id"],
            )
            self.assertEqual(evaluated["result"]["result"], "42")
            mutation=debugging.invoke(self.execution_root,'debug-evaluate',**args,
                expression="__import__('pathlib').Path('generated.py').write_text('print(42)')",
                frame_id=value['stack'][0]['id'])
            self.assertTrue(mutation['ok'],mutation)
            from loop import change_history
            change=change_history.detail(self.t['id'],mutation['changeId'])
            generated=next(i for i,f in enumerate(change['files']) if f['path']=='generated.py')
            self.assertIn('+print(42)',change_history.file_page(self.t['id'],mutation['changeId'],generated,change['revision'])['text'])
            self.select_project_code(False)
            blocked_evaluation = debugging.invoke(
                self.execution_root,
                "debug-evaluate",
                **args,
                expression="value + 1",
                frame_id=value["stack"][0]["id"],
            )
            blocked_query = debugging.invoke(
                self.execution_root,
                "debug-query",
                **args,
                view="variables",
                reference=ref,
            )
            for blocked in (blocked_evaluation, blocked_query):
                self.assertFalse(blocked["ok"], blocked)
                self.assertEqual(blocked["code"], "resource_denied", blocked)
            self.assertTrue(
                debugging.invoke(self.execution_root, "debug-stop", **args)["ok"]
            )
            self.assertEqual(
                debugging.inspect(self.t["id"], value["id"])["state"], "exited"
            )
            with self.assertRaises(W.Problem) as blocked_history:
                change_history.detail(self.t["id"], result["changeId"])
            self.assertEqual(blocked_history.exception.code, "resource_denied")
            self.select_project_code(True)
            self.assertEqual(change_history.detail(self.t["id"], result["changeId"])["state"], "observed")
        finally:
            reset_call(token)

    def test_registration_failure_closes_real_adapter(self):
        from loop import debugging
        from unittest.mock import patch

        self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/debug-register"])
        token = set_call(
            dict(
                sessionId=self.t["id"],
                runId="register",
                actionId="start",
                tool="start_python_debug",
            )
        )
        created = []
        original = W.Debugger

        def create(ws, **kwargs):
            d = original(ws, **kwargs)
            created.append(d)
            return d

        try:
            with (
                patch.object(W, "Debugger", side_effect=create),
                patch.object(
                    debugging, "atomic_json", side_effect=OSError("fixture disk full")
                ),
            ):
                result = debugging.invoke(
                    self.execution_root,
                    "debug-start",
                    resource_id=self.r["id"],
                    program="calc.py",
                    expected_revision=W.current_revision(self.ws),
                )
            self.assertFalse(result["ok"], result)
            self.assertEqual(len(created), 1)
            self.assertIsNotNone(created[0].p.poll())
            self.assertNotIn(created[0].id, W._debuggers)
        finally:
            for d in created:
                d.close()
            reset_call(token)

    def test_archive_and_adapter_crash_end_owned_process_family(self):
        from loop import debugging

        path = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/debug-family"])
        (path / "debug.py").write_text("import os\nvalue = 41\nvalue += 1\n")
        token = set_call(
            dict(
                sessionId=self.t["id"],
                runId="family",
                actionId="start",
                tool="start_python_debug",
            )
        )
        try:
            result = debugging.invoke(
                self.execution_root,
                "debug-start",
                resource_id=self.r["id"],
                program="debug.py",
                lines=[3],
                expected_revision=W.current_revision(self.ws),
            )
            self.assertTrue(result["ok"], result)
            did = result["debugger"]["id"]
            d = W._debuggers[did]
            self.addCleanup(d.close)
            pid = debugging.invoke(
                self.execution_root,
                "debug-evaluate",
                resource_id=self.r["id"],
                debugger_id=did,
                expression="os.getpid()",
                frame_id=result["debugger"]["stack"][0]["id"],
            )
            child = int(pid["result"]["result"])
            self.assertIsNotNone(W.RT.identity(child))
            d.p.kill()
            d.p.wait(timeout=5)
            self.assertEqual(debugging.inspect(self.t["id"], did)["state"], "exited")
            self.assertIsNone(W.RT.identity(child))
            second = debugging.invoke(
                self.execution_root,
                "debug-start",
                resource_id=self.r["id"],
                program="debug.py",
                lines=[3],
                expected_revision=W.current_revision(self.ws),
            )
            self.assertTrue(second["ok"], second)
            d2 = W._debuggers[second["debugger"]["id"]]
            self.addCleanup(d2.close)
            code, response = self.call(
                "POST", "/" + self.t["id"] + "/archive", {"archived": True}
            )
            self.assertEqual(code, 200, response)
            self.assertIsNotNone(d2.p.poll())
        finally:
            reset_call(token)

    def test_revocation_during_initialize_prevents_program_launch(self):
        from loop import debugging

        path = self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/debug-revoke"])
        (path / "debug.py").write_text(
            "from pathlib import Path\nPath('executed.txt').write_text('bad')\n"
        )
        token = set_call(
            dict(
                sessionId=self.t["id"],
                runId="revoke",
                actionId="start",
                tool="start_python_debug",
            )
        )
        revoked = False

        def live():
            nonlocal revoked
            if not revoked and any(
                d.workspace["id"] == self.ws["id"]
                and any(m.get("command") == "initialize" for m in d.messages)
                for d in W._debuggers.values()
            ):
                revoked = True
                self.select_project_code(False)

        try:
            result = debugging.invoke(
                self.execution_root,
                "debug-start",
                resource_id=self.r["id"],
                program="debug.py",
                expected_revision=W.current_revision(self.ws),
                validate_live=live,
            )
            self.assertTrue(revoked)
            self.assertFalse(result["ok"], result)
            self.assertEqual(result["code"], "resource_denied")
            self.assertFalse((path / "executed.txt").exists())
        finally:
            reset_call(token)

    def test_recovered_handle_is_unknown_and_cancel_cleans_target(self):
        from loop import debugging

        self.setup_code(permission_mode="full")
        W.safe_git(self.ws, ["switch", "-c", "agent/debug-cancel"])
        token = set_call(
            dict(
                sessionId=self.t["id"],
                runId="cancel-run",
                actionId="start-cancel",
                tool="start_python_debug",
            )
        )
        try:
            result = debugging.invoke(
                self.execution_root,
                "debug-start",
                resource_id=self.r["id"],
                program="calc.py",
                expected_revision=W.current_revision(self.ws),
            )
            self.assertTrue(result["ok"], result)
            did = result["debugger"]["id"]
            self.addCleanup(lambda: debugging.stop(self.t["id"], did))
            d = W._debuggers.pop(did)
            try:
                self.assertEqual(
                    debugging.inspect(self.t["id"], did)["state"], "unknown"
                )
                self.assertFalse(
                    debugging.invoke(
                        self.execution_root,
                        "debug-stop",
                        resource_id=self.r["id"],
                        debugger_id=did,
                    )["ok"]
                )
                self.assertIsNone(d.p.poll())
            finally:
                W._debuggers[did] = d
            code, response = self.call("POST", "/" + self.t["id"] + "/stop")
            self.assertEqual(code, 200, response)
            self.assertIsNotNone(d.p.poll())
            self.assertEqual(debugging.inspect(self.t["id"], did)["state"], "exited")
        finally:
            reset_call(token)
