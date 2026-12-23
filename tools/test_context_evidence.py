"""Exercise the desktop's read-only context queries with original retained evidence."""
import json
import unittest
from unittest.mock import patch

from loop import context_manager, evidence, tool_spill, workbench as W
from loop.filelock import atomic_json
from tools.test_conversations import ConversationFixture
from tools import test_tool_spill


class ContextEvidenceTests(ConversationFixture, unittest.TestCase):
    source = test_tool_spill.FormattedHistoryTests.source
    fixture = test_tool_spill.FormattedHistoryTests.fixture
    retained = test_tool_spill.FormattedHistoryTests.retained

    def get(self, ident, suffix="", **query):
        status, body = W.handle(
            "GET", "/api/v2/conversations/threads/" + ident + "/context" + suffix,
            {key: [str(value)] for key, value in query.items()}, {}, self.sv,
        )
        if status != 200:
            raise W.Problem(body["code"], body["error"], status)
        return body

    def saved(self, ident, **changes):
        directory = self.sv._resolve_sid(ident)
        snapshot = dict(
            id="request-a", runId="run", role="executor", at=1,
            model={"name": "local-fixture"}, state="prepared", requestVersion="original-request",
            results=[],
        )
        snapshot.update(changes)
        path = directory / "context-requests" / (snapshot["id"] + ".json")
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, snapshot)
        return snapshot, path

    def test_delivery_uses_only_the_matching_observed_response(self):
        _, thread = self.call("POST")
        ident = thread["id"]
        snapshot, original = self.saved(ident)
        before = original.read_bytes()
        file = original.parent.parent / "model-responses" / original.name
        file.parent.mkdir()
        row = dict(version=1, snapshot_id=snapshot["id"], runId="run", role="executor",
                   requestVersion=snapshot["requestVersion"], frames=0, state="error")
        self.assertEqual(self.get(ident)["snapshot"]["delivery"], {"status": "unconfirmed"})
        for change in ({}, {"frames": 1, "requestVersion": "another-request"},
                       {"frames": 1, "snapshot_id": "request-b"}, {"replyReturned": False}):
            atomic_json(file, dict(row, **change))
            self.assertEqual(self.get(ident)["snapshot"]["delivery"], {"status": "unconfirmed"})
        atomic_json(file, dict(row, frames=2))
        self.assertEqual(
            self.get(ident)["snapshot"]["delivery"],
            {"status": "confirmed", "evidence": "provider_response"},
        )
        self.assertEqual(original.read_bytes(), before)

    def test_checkpoint_continuations_bind_message_and_live_rights(self):
        _, thread = self.call("POST")
        ident = thread["id"]
        resource = dict(id="source", name="source", kind="documents",
                        permission="read", path=str(self.root.resolve()))
        W.change_registry(lambda data: data["threads"][ident].update(
            attachments={"source": resource}, resourceIds=["source"],
        ))
        directory = self.sv._resolve_sid(ident) / "context-checkpoints"
        directory.mkdir()
        message = dict(role="assistant", content="原记录🙂" * 1500, reasoning_content="private marker")
        original = dict(messages=[message, message])
        for checkpoint in ("a" * 32, "b" * 32):
            record = dict(id=checkpoint, runId="run", role="executor", original=original,
                          resourceScope={"resources": [resource]},
                          sourceVersion=context_manager.fingerprint(original))
            record["recordVersion"] = context_manager.fingerprint(record)
            atomic_json(directory / ("cp-" + checkpoint + ".json"), record)
        key = dict(checkpoint="a" * 32, message=0)
        first = self.get(ident, "/evidence", **key)
        self.assertTrue(first["hasMore"])
        continuation = dict(offset=first["nextOffset"], version=first["version"])
        second = self.get(ident, "/evidence", **key, **continuation)
        self.assertIn("原记录", second["text"])
        self.assertNotIn("private marker", first["text"] + second["text"])
        for changed in (dict(key, checkpoint="b" * 32), dict(key, message=1)):
            with self.assertRaises(W.Problem) as stale:
                self.get(ident, "/evidence", **changed, **continuation)
            self.assertEqual(stale.exception.code, "history_changed")
        W.change_registry(lambda data: data["threads"][ident]["attachments"]["source"].update(permission="none"))
        with self.assertRaises(W.Problem) as revoked:
            self.get(ident, "/evidence", **key, **continuation)
        self.assertEqual(revoked.exception.code, "resource_denied")

    def test_out_of_line_result_uses_original_action_bytes_and_same_snapshot_cursor(self):
        thread, action, _, raw = self.retained()
        ident = thread["id"]
        digest = evidence.detail(ident, action, self.sv)["formattedOutput"]["hash"]
        result = dict(actionId=action, actionRunId="run", spillHash=digest)
        self.saved(ident, results=[result])
        self.saved(ident, id="request-b", results=[result])
        self.saved(ident, id="unrelated")
        key = dict(snapshot="request-a", action=action)
        first = self.get(ident, "/evidence", **key)
        self.assertTrue(first["hasMore"])
        self.assertEqual(first["text"], raw[:len(first["text"])])
        continuation = dict(offset=first["nextOffset"], version=first["version"])
        page = self.get(ident, "/evidence", **key, **continuation)
        self.assertEqual(page["source"]["actionId"], action)
        with self.assertRaises(W.Problem) as stale:
            self.get(ident, "/evidence", snapshot="request-b", action=action, **continuation)
        self.assertEqual(stale.exception.code, "history_changed")
        with self.assertRaises(W.Problem) as unrelated:
            self.get(ident, "/evidence", snapshot="unrelated", action=action)
        self.assertEqual(unrelated.exception.code, "evidence_missing")
        _, other = self.call("POST")
        with self.assertRaises(W.Problem):
            self.get(other["id"], "/evidence", **key)
        with patch.object(tool_spill, "access_version", return_value="scope-changed"):
            with self.assertRaises(W.Problem) as revoked:
                self.get(ident, "/evidence", **key, **continuation)
            self.assertEqual(revoked.exception.code, "resource_denied")


if __name__ == "__main__":
    unittest.main()
