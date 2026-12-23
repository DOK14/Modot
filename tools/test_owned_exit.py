"""Early startup exit requires the original backend process handle."""

import subprocess
import sys
import unittest
from loop import runtime as R
from tools.test_conversations import ConversationFixture


class OwnedExitTests(ConversationFixture, unittest.TestCase):
    def test_original_popen_can_attest_exit_but_recovered_pid_cannot(self):
        _, item = self.call("POST")
        directory = self.sv._resolve_sid(item["id"])
        process = subprocess.Popen(
            [sys.executable, "-c", "pass"], creationflags=0x08000000
        )
        row = R.register(directory, process.pid)
        process.wait(timeout=5)
        self.assertFalse(
            R.confirm_owned_exit(
                directory, row["run_id"], R.RecoveredProcess(directory), True
            )
        )
        self.assertFalse(R.confirm_owned_exit(directory, "b" * 32, process, True))
        self.assertTrue(R.confirm_owned_exit(directory, row["run_id"], process, True))
        self.assertEqual(R.read(directory)["outcome"], "startup_cancelled")
        self.assertFalse(R.status(directory)["active"])
