"""Real isolated checks: explicit environment reuse is distinct from source/evidence reuse."""
import os
from pathlib import Path
import time
import unittest
import uuid
from unittest.mock import patch

from loop import code_service as C, verification_workspace as pool
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


class EarlyPreparationTests(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.code = self.setup_code()
        self.session.run_id = uuid.uuid4().hex
        self.session.task_input = dict(id="early-test-task", revision=1)
        self.scope = (self.t["id"], self.session.run_id, self.r["id"], self.session.task_input["id"])
        runtime = patch.dict(os.environ, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(os.sys.executable).parent))
        runtime.start()
        self.addCleanup(runtime.stop)

    def test_explicit_unavailable_foreign_or_busy_environment_never_falls_back(self):
        scope = self.scope
        with self.assertRaises(C.W.Problem):
            pool.checkout(scope, "f"*32)
        lease = pool.checkout(scope, "new")
        with self.assertRaisesRegex(C.W.Problem, "进程使用"):
            pool.checkout(scope, lease["environmentId"])
        with self.assertRaises(C.W.Problem):
            pool.checkout((*scope, "other-task"), lease["environmentId"])
        pool.release(lease)
        pool.environments(scope, lease["environmentId"], remove=True)

    def test_stop_joins_process_family_and_keeps_explicit_partial_environment(self):
        from loop import safe_executor
        process = safe_executor.start(["python", "-c", "import os,time;from pathlib import Path;(Path(os.environ['MODOT_TEST_ENV'])/'partial').write_text('started');time.sleep(60)"],
            cwd=self.code, defer_cleanup=True, workspace_scope=self.scope, environment_id="new")
        ident = process.workspace_lease["environmentId"]
        marker = process.base/"environment/partial"
        until = time.monotonic()+10
        while not marker.exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(.03)
        process.kill()
        process.wait_cleanup()
        process.stdout.close()
        process.stderr.close()
        self.assertIsNotNone(process.poll())
        self.assertFalse(pool.environments(self.scope, ident)["environments"][0]["busy"])
        self.assertEqual(marker.read_text(), "started")

    def test_unsafe_explicit_environment_is_not_silently_recreated(self):
        from loop import safe_executor
        scope = self.scope
        process = safe_executor.start(["python", "-c", "print('ok')"], cwd=self.code,
            defer_cleanup=True, workspace_scope=scope, environment_id="new")
        ident = process.workspace_lease["environmentId"]
        self.assertEqual(process.wait(30), 0, process.stderr.read())
        process.wait_cleanup()
        process.stdout.close()
        process.stderr.close()
        lease = pool.checkout(scope, ident)
        os.link(self.code/"calc.py", lease["base"]/"environment/unsafe")
        pool.release(lease)
        with self.assertRaisesRegex(C.W.Problem, "重定向"):
            safe_executor.start(["python","-c","raise AssertionError('must not launch')"],cwd=self.code,
                defer_cleanup=True,workspace_scope=scope,environment_id=ident)
        self.assertEqual(pool.environments(scope)["environments"], [])


if __name__ == "__main__":
    unittest.main()
