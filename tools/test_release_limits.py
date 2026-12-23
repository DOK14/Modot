"""Release capacity checks at the authenticated workbench and history seams."""

import sys
import json
import os
import time
import unittest
from tools.test_conversations import ConversationFixture
from loop import workbench as W


class ReleaseLimitsTests(ConversationFixture, unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows file-name boundary")
    def test_atomic_metadata_near_windows_path_limit_keeps_actual_name(self):
        from loop.filelock import atomic_json, read_text

        name = "a" * 60 + ".json"
        padding = 248 - len(str(self.root)) - len(name) - 2
        self.assertGreater(padding, 0)
        path = self.root / ("r" * padding) / name
        atomic_json(path, {"revision": 1})
        atomic_json(path, {"revision": 2})
        self.assertEqual(json.loads(read_text(path)), {"revision": 2})

    def test_background_log_drains_after_capacity_without_changing_exit(self):
        from loop import process_log

        path = self.root / "background.log"
        process = process_log.spawn(
            [
                sys.executable,
                "-c",
                "import sys;sys.stdout.buffer.write(b'x'*35000000);sys.exit(7)",
            ],
            cwd=self.root,
            log=path,
        )
        self.assertEqual(process.wait(timeout=20), 7)
        process._harness_log_thread.join(5)
        self.assertFalse(process._harness_log_thread.is_alive())
        self.assertEqual(path.stat().st_size, 32 * 1024 * 1024)
        notice = process_log.status(path)
        self.assertTrue(notice["truncated"])
        self.assertTrue(notice["notice"])

    def test_event_capacity_keeps_prior_evidence_and_refuses_new_work(self):
        from unittest.mock import patch
        from loop import session as S

        directory = self.root / "capacity-session"
        session = S.Session(directory)
        session.emit("say", text="prior evidence")
        with patch.object(S, "MAX_EVENT_LOG", 1024):
            with self.assertRaisesRegex(RuntimeError, "容量"):
                session.emit("say", text="x" * 2048)
            self.assertEqual([r["text"] for r in session.events()], ["prior evidence"])
            with self.assertRaisesRegex(RuntimeError, "容量"):
                S.Session(directory)

    def test_listing_counts_skip_oversized_lines_and_report_catching_up(self):
        from loop import event_index as EI

        path = self.root / "large-line.jsonl"
        with path.open("wb") as stream:
            stream.write(b"x" * (12 * 1024 * 1024) + b"\n")
            stream.write(json.dumps({"seq": 1, "text": "real"}).encode() + b"\n")
        first = EI.count_snapshot(path)
        self.assertTrue(first["catchingUp"])
        self.assertEqual(first["count"], 0)
        for _ in range(8):
            result = EI.count_snapshot(path)
            if not result["catchingUp"]:
                break
        self.assertFalse(result["catchingUp"])
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["skippedLines"], 1)

    def test_noisy_command_finishes_with_an_explicit_bounded_output(self):
        directory = self.root / "noisy-project"
        directory.mkdir()
        workspace = W.register(str(directory))
        code, run = W.handle(
            "POST",
            "/api/v2/workspaces/" + workspace["id"] + "/checks",
            {},
            {
                "argv": [
                    sys.executable,
                    "-c",
                    "import sys;sys.stdout.buffer.write(('中'*14000000).encode());print('TAIL_NOT_RETAINED')",
                ]
            },
            self.sv,
        )
        self.assertEqual(code, 200)
        route = "/api/v2/processes/" + run["id"]
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            code, result = W.handle("GET", route, {}, {}, self.sv)
            if result["process"]["state"] not in {"running", "starting"}:
                break
            time.sleep(0.05)
        self.assertEqual(result["process"]["exitCode"], 0, result)
        self.assertTrue(
            result.get("truncated"),
            "capacity loss must never look like complete evidence",
        )
        self.assertEqual(result["outputLimitBytes"], 32 * 1024 * 1024)
        self.assertTrue(result["outputNotice"])
        self.assertNotIn("\ufffd", result["text"])
        code, end = W.handle(
            "GET", route, {"after": [str(32 * 1024 * 1024)]}, {}, self.sv
        )
        self.assertEqual(code, 200)
        self.assertEqual(end["text"], "")
        self.assertFalse(end["hasMore"])
        self.assertTrue(end["truncated"])


if __name__ == "__main__":
    unittest.main()
