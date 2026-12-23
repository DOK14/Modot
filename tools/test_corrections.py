import json
import threading
import unittest
import uuid
from pathlib import Path
from tools import test_evidence_questions as Q
from tools.test_conversations import ConversationFixture
from loop import workbench as W, evidence, corrections
from loop.session import Session


class CorrectionTests(ConversationFixture, unittest.TestCase):
    source = Q.EvidenceQuestionTests.source

    def test_evidence_read_failure_after_target_check_is_immediately_unable(self):
        from unittest.mock import patch

        for failure in (
            W.Problem("evidence_missing", "removed", 410),
            OSError("read failed"),
        ):
            with self.subTest(failure=failure):
                parent, aid = self.source()
                self.call(
                    "POST",
                    "/" + parent["id"] + "/corrections",
                    self.proposal(parent, aid),
                )
                real = evidence.output
                calls = []

                def failing(*args, **kwargs):
                    calls.append(1)
                    if len(calls) == 2:
                        raise failure
                    return real(*args, **kwargs)

                messages = []
                with patch.object(evidence, "output", side_effect=failing):
                    self.assertEqual(
                        corrections.deliver(
                            Session(self.root / parent["id"]), messages, "r", 1
                        ),
                        0,
                    )
                self.assertEqual(messages, [])
                self.assertEqual(
                    self.call("GET", "/" + parent["id"] + "/corrections")[1][
                        "corrections"
                    ][0]["state"],
                    "unable",
                )

    def test_revision_race_between_validation_and_snapshot_is_not_applied(self):
        from unittest.mock import patch

        parent, aid = self.source()
        body = self.proposal(parent, aid)
        self.call("POST", "/" + parent["id"] + "/corrections", body)
        real = corrections.target

        def changed(*args, **kwargs):
            result = real(*args, **kwargs)
            with (self.root / parent["id"] / "events.jsonl").open("a") as stream:
                stream.write(
                    json.dumps(
                        dict(
                            seq=2,
                            run_id="run",
                            act="action",
                            action_id=aid,
                            tool="check",
                            state="failed",
                        )
                    )
                    + "\n"
                )
            return result

        messages = []
        with patch.object(corrections, "target", side_effect=changed):
            self.assertEqual(
                corrections.deliver(
                    Session(self.root / parent["id"]), messages, "r", 1
                ),
                0,
            )
        self.assertEqual(messages, [])
        self.assertEqual(
            self.call("GET", "/" + parent["id"] + "/corrections")[1]["corrections"][0][
                "state"
            ],
            "unable",
        )

    def test_total_utf8_budget_rejects_before_writing_and_preserves_readable_queue(
        self,
    ):
        from unittest.mock import patch

        parent, aid = self.source()
        url = "/" + parent["id"] + "/corrections"
        path, _ = corrections.files(self.root / parent["id"])
        last = None
        with (
            patch.object(corrections, "MAX_BYTES", 96 * 1024),
            patch.object(corrections, "ADMISSION_RESERVE", 8 * 1024),
        ):
            for _ in range(20):
                body = self.proposal(
                    parent, aid, **({"supersedes": last} if last else {})
                )
                body["text"] = "😀" * 4000
                original = path.read_bytes() if path.exists() else None
                code, value = self.call("POST", url, body)
                if code == 409:
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(self.call("GET", url)[0], 200)
                    break
                self.assertEqual(code, 200, value)
                last = body["id"]
            else:
                self.fail("total byte limit was not enforced")

    def test_read_tool_only_exposes_explicitly_delivered_same_conversation_target(self):
        from loop.tools import default_registry, set_call, reset_call
        from loop import projects
        from loop.provider import Msg

        parent, aid = self.source({"text": "historic selected output " * 500})
        session = Session(self.root / parent["id"])
        body = self.proposal(parent, aid)
        self.call("POST", "/" + parent["id"] + "/corrections", body)
        root = W.workspace(projects.conversation(parent["id"])["workspaceId"])["path"]
        reg = default_registry(root, sub_dir=session.dir / "sub")
        reader = reg.get("read_correction_evidence")
        token = set_call(
            {
                "sessionId": parent["id"],
                "runId": "r",
                "actionId": "a",
                "tool": "read_correction_evidence",
            }
        )
        try:
            with self.assertRaises(W.Problem):
                reader.fn(correction_id=body["id"])
            messages = [Msg("user", "work")]
            corrections.deliver(session, messages, "r", 1)
            self.assertIn("historic selected output", messages[-1].content)
            self.assertIn("read_correction_evidence", messages[-1].content)
            page = reader.fn(correction_id=body["id"])
            self.assertTrue(page["hasMore"])
            self.assertIn(
                "historic selected output",
                reader.fn(correction_id=body["id"], after=page["next"])["text"],
            )
            _, other = self.call("POST")
            wrong_root = W.workspace(projects.conversation(other["id"])["workspaceId"])[
                "path"
            ]
            with self.assertRaises(W.Problem):
                corrections.tool_read(wrong_root, body["id"], directory=session.dir)
        finally:
            reset_call(token)

    def proposal(self, parent, aid, **extra):
        detail = evidence.detail(parent["id"], aid, self.sv)
        return dict(
            id=uuid.uuid4().hex,
            text="保留原需求，纠正这一处",
            target=dict(
                kind="action", id=aid, revision=corrections.action_revision(detail)
            ),
            **extra,
        )

    def test_retry_is_idempotent_and_superseded_is_not_delivered(self):
        parent, aid = self.source()
        body = self.proposal(parent, aid)
        url = "/" + parent["id"] + "/corrections"
        code, first = self.call("POST", url, body)
        self.assertEqual(code, 200, first)
        self.assertEqual(self.call("POST", url, body)[1]["id"], first["id"])
        self.assertEqual(self.call("POST", url, dict(body, text="different"))[0], 409)
        replacement = self.proposal(parent, aid, supersedes=first["id"])
        self.assertEqual(self.call("POST", url, replacement)[0], 200)
        rows = self.call("GET", url)[1]["corrections"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["state"], "superseded")

    def test_final_reply_does_not_drop_a_correction_received_during_model_call(self):
        from loop import loop as L
        from loop.provider import Reply
        from loop.tools import Registry

        parent, aid = self.source()
        session = Session(self.root / parent["id"])
        seen = []
        outer = self

        class Provider:
            def chat(self, messages, *args, **kwargs):
                seen.append([m.dump() for m in messages])
                if len(seen) == 1:
                    outer.call(
                        "POST",
                        "/" + parent["id"] + "/corrections",
                        outer.proposal(parent, aid),
                    )
                return Reply(text="done")

        result = L.run(
            "work",
            Provider(),
            Registry(),
            lambda _: {"ok": True},
            session=session,
            max_turns=3,
        )
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(len(seen), 2)
        self.assertTrue(any("[human-correction:" in str(m["content"]) for m in seen[1]))

    def test_correction_waits_for_inflight_tool_and_is_checkpointed_before_next_model_call(
        self,
    ):
        from loop import loop as L
        from loop.provider import MockProvider
        from loop.tools import Registry, Tool

        parent, aid = self.source()
        session = Session(self.root / parent["id"])
        entered, release = threading.Event(), threading.Event()

        def blocking():
            entered.set()
            if not release.wait(8):
                raise RuntimeError("test timeout")
            return {"ok": True}

        reg = Registry().add(
            Tool(
                "inflight",
                "test",
                {},
                blocking,
                zone="offflow",
                kind="read",
                readonly=True,
            )
        )
        provider = MockProvider(
            [{"tool": "inflight", "args": {}}, {"text": "修正后答复"}]
        )
        result = {}
        runner = threading.Thread(
            target=lambda: result.update(
                L.run(
                    "work",
                    provider,
                    reg,
                    lambda _: {"ok": True},
                    session=session,
                    max_turns=3,
                )
            )
        )
        runner.start()
        self.addCleanup(lambda: release.set())
        self.assertTrue(entered.wait(5))
        body = self.proposal(parent, aid)
        code, queued = self.call("POST", "/" + parent["id"] + "/corrections", body)
        self.assertEqual(code, 200, queued)
        self.assertEqual(queued["state"], "queued")
        release.set()
        runner.join(10)
        self.assertFalse(runner.is_alive())
        self.assertEqual(result["status"], "success", result)
        row = self.call("GET", "/" + parent["id"] + "/corrections")[1]["corrections"][0]
        self.assertEqual(row["state"], "applied_at_boundary")
        self.assertTrue(
            any(
                "[human-correction:" + body["id"] + "]" in str(m["content"])
                for m in session.load()["msgs"]
            )
        )

    def test_queue_limit_and_changed_artifact_fail_without_claiming_application(self):
        from loop import artifacts

        parent, aid = self.source()
        first = artifacts.publish(
            parent["id"], {"title": "report", "text": "v1"}, {"actor": "user"}
        )
        body = dict(
            id=uuid.uuid4().hex,
            text="revise",
            target=dict(
                kind="artifact", id=first["id"], versionId=first["version"]["id"]
            ),
        )
        url = "/" + parent["id"] + "/corrections"
        self.assertEqual(self.call("POST", url, body)[0], 200)
        artifacts.publish(
            parent["id"],
            {
                "title": "report",
                "text": "v2",
                "artifactId": first["id"],
                "expectedVersion": first["version"]["id"],
            },
            {"actor": "user"},
        )
        corrections.deliver(Session(self.root / parent["id"]), [], "r", 1)
        self.assertEqual(self.call("GET", url)[1]["corrections"][0]["state"], "unable")
        for _ in range(32):
            self.assertEqual(self.call("POST", url, self.proposal(parent, aid))[0], 200)
        self.assertEqual(self.call("POST", url, self.proposal(parent, aid))[0], 409)
        queued = self.call("GET", url)[1]["corrections"][0]
        replacement = self.proposal(parent, aid, supersedes=queued["id"])
        self.assertEqual(self.call("POST", url, replacement)[0], 200)
        rows = corrections.load(corrections.files(self.root / parent["id"])[0])
        self.assertEqual(sum(r["state"] in corrections.PENDING for r in rows), 32)

    def test_paused_queue_is_only_delivered_on_resume_and_crash_reconciles_checkpoint(
        self,
    ):
        from loop import loop as L
        from loop.provider import MockProvider, Msg
        from loop.tools import Registry

        parent, aid = self.source()
        session = Session(self.root / parent["id"])
        body = self.proposal(parent, aid)
        url = "/" + parent["id"] + "/corrections"
        self.call("POST", url, body)
        L.run(
            "work",
            MockProvider([{"text": "done"}]),
            Registry(),
            lambda _: {"ok": True},
            session=session,
            should_stop=lambda: True,
        )
        self.assertEqual(self.call("GET", url)[1]["corrections"][0]["state"], "queued")
        L.run(
            "work",
            MockProvider([{"text": "done"}]),
            Registry(),
            lambda _: {"ok": True},
            session=session,
        )
        self.assertEqual(
            self.call("GET", url)[1]["corrections"][0]["state"], "applied_at_boundary"
        )
        path, lock = corrections.files(session.dir)
        with lock:
            rows = corrections.load(path)
            rows[0]["state"] = "applying"
            W.atomic_json(path, rows)
        messages = [Msg.load(m) for m in session.load()["msgs"]]
        count = len(messages)
        self.assertEqual(corrections.deliver(session, messages, "resume", 2), 0)
        self.assertEqual(len(messages), count)
        self.assertEqual(
            self.call("GET", url)[1]["corrections"][0]["state"], "applied_at_boundary"
        )
