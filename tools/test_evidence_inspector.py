"""Evidence inspection through conversation routes and actual append-only facts."""

import json
import unittest
from tools.test_conversations import ConversationFixture


class EvidenceInspectorTests(ConversationFixture, unittest.TestCase):
    def test_late_duplicate_actions_filters_redaction_and_missing_history(self):
        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        aid = "a" * 32
        rows = [
            dict(
                seq=3,
                act="action",
                action_id=aid,
                run_id="r",
                tool="run_project_check",
                role="executor",
                state="failed",
                finishedAt=12,
                error="bad",
            ),
            dict(
                seq=1,
                act="action",
                action_id=aid,
                run_id="r",
                tool="run_project_check",
                role="executor",
                state="running",
                startedAt=10,
                location="fixture",
                args={"password": "short-secret"},
            ),
            dict(
                seq=2,
                act="tool",
                action_id=aid,
                run_id="r",
                tool="run_project_check",
                role="executor",
                ok=False,
                out="failed summary",
            ),
            dict(seq=4, act="tool", tool="old_tool", out="historical summary"),
        ]
        (directory / "events.jsonl").write_text(
            "\n".join(json.dumps(x) for x in rows + [rows[0]]) + "\n", encoding="utf-8"
        )
        code, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertEqual(code, 200, page)
        self.assertEqual(len(page["actions"]), 2)
        self.assertEqual(page["gapCount"], 0)
        self.assertEqual(page["duplicateCount"], 1)
        code, detail = self.call("GET", "/" + thread["id"] + "/evidence/" + aid)
        self.assertEqual(detail["state"], "failed")
        self.assertEqual(detail["startedAt"], 10)
        self.assertNotIn("short-secret", str(detail))
        self.assertIn("output", detail["missingFields"])
        # Use the route query argument rather than embedding a literal query in a path.
        from loop import workbench as W

        code, filtered = W.handle(
            "GET",
            "/api/v2/conversations/threads/" + thread["id"] + "/evidence",
            {"failed": ["1"], "role": ["executor"]},
            {},
            self.sv,
        )
        self.assertEqual([x["id"] for x in filtered["actions"]], [aid])

    def test_position_and_live_log_use_the_exact_action_and_round(self):
        from loop import code_service, evidence, workbench as W

        _, thread = self.call("POST")
        ident = thread["id"]
        directory = self.root / ident
        aid, neighbor, other = "a" * 32, "b" * 32, "c" * 32
        rows = [
            dict(seq=seq, act="action", action_id=action, run_id=run,
                 tool="run_project_check", role="executor", state="running")
            for seq, action, run in [(1, other, "previous"), (2, aid, "current"), (3, neighbor, "current")]
        ]
        (directory / "events.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
        position = evidence.action_position(ident, aid, self.sv)
        self.assertEqual((position["index"], position["total"]), (1, 2))
        self.assertEqual([step["id"] for step in position["nearby"]], [aid, neighbor])

        process = "d" * 32
        source = dict(sessionId=ident, actionId=aid, runId="current")
        code_service.record(ident, dict(id="op", operation="check", source=source, processId=process))
        W.atomic_json(W.record_path(process), dict(id=process, conversationId=ident,
                                                   source=source, state="completed"))
        W.append_output(process, "实际日志\n尚未换行")
        live = evidence.output(ident, aid, 0, self.sv, readable=True, live=True)
        self.assertEqual(live["text"], "实际日志\n")
        self.assertFalse(live["complete"])
        self.assertEqual(evidence.output(ident, neighbor, 0, self.sv, live=True)["text"], "")
        self.assertEqual(evidence.output(ident, aid, 0, self.sv)["text"], "")

    def test_immutable_output_pages_source_change_and_projection_rebuild(self):
        from loop import evidence, workbench as W
        from types import SimpleNamespace

        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        aid = "b" * 32
        meta = evidence.capture(
            SimpleNamespace(dir=directory),
            aid,
            dict(password="short-secret", text="长" * 10000, tail="ACTUAL_END"),
        )
        row = dict(
            seq=1, act="action", action_id=aid, state="completed", outputEvidence=meta
        )
        (directory / "events.jsonl").write_text(
            json.dumps(row) + "\n", encoding="utf-8"
        )
        offset = 0
        pieces = []
        while True:
            code, page = W.handle(
                "GET",
                "/api/v2/conversations/threads/"
                + thread["id"]
                + "/evidence/"
                + aid
                + "/output",
                {"after": [str(offset)]},
                {},
                self.sv,
            )
            self.assertEqual(code, 200, page)
            pieces.append(page["text"])
            if not page["hasMore"]:
                break
            self.assertGreater(page["next"], offset)
            offset = page["next"]
        result = json.loads("".join(pieces))
        self.assertEqual(result["tail"], "ACTUAL_END")
        self.assertNotIn("short-secret", str(result))
        (directory / "evidence.sqlite3").unlink()
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 200
        )
        (directory / "evidence-output" / (aid + ".json")).write_text("changed")
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid + "/output")[0],
            409,
        )

    def test_gap_late_fill_partial_line_and_log_replacement(self):
        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        p = directory / "events.jsonl"
        a = "c" * 32
        p.write_text(
            json.dumps(dict(seq=3, act="action", action_id=a, state="completed"))
            + "\n"
            + json.dumps(dict(seq=1, act="action", action_id=a, state="running"))
            + "\n"
            + '{"seq":2',
            encoding="utf-8",
        )
        _, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertEqual(page["gapCount"], 1)
        with p.open("a", encoding="utf-8") as stream:
            stream.write(',"act":"note"}\n')
        _, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertEqual(page["gapCount"], 0)
        self.assertEqual(page["actions"][0]["state"], "completed")
        p.write_text(
            json.dumps(dict(seq=1, act="tool", tool="new-history")) + "\n",
            encoding="utf-8",
        )
        _, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertEqual(len(page["actions"]), 1)
        self.assertEqual(page["actions"][0]["tool"], "new-history")
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + a)[0], 404
        )

    def test_longer_replacement_and_late_approval_cannot_keep_false_facts(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        aid = "d" * 32
        p.write_text(
            json.dumps(dict(seq=1, act="action", action_id=aid, state="completed"))
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 200
        )
        p.write_text(
            json.dumps(
                dict(
                    seq=1,
                    act="action",
                    action_id="e" * 32,
                    state="completed",
                    args={"padding": "x" * 1000},
                )
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 404
        )
        with p.open("a", encoding="utf-8") as stream:
            stream.write(
                json.dumps(dict(seq=2, act="needs_human", action_id="e" * 32)) + "\n"
            )
        _, detail = self.call("GET", "/" + thread["id"] + "/evidence/" + "e" * 32)
        self.assertEqual(detail["state"], "unknown")
        self.assertTrue(detail["stateConflict"])

    def test_unindexed_reference_is_pending_not_missing_and_state_is_bounded(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        with p.open("w", encoding="utf-8") as stream:
            for seq in range(1, 31):
                stream.write(
                    json.dumps(
                        dict(
                            seq=seq,
                            act="action",
                            action_id=f"{seq:032x}",
                            state="x" * 240000,
                        )
                    )
                    + "\n"
                )
        code, detail = self.call(
            "GET", "/" + thread["id"] + "/evidence/" + f"{30:032x}"
        )
        self.assertEqual(code, 425, detail)
        self.assertEqual(detail["code"], "evidence_indexing")
        _, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertLess(len(json.dumps(page)), 1024 * 1024)
        self.assertTrue(all(a["state"] == "unknown" for a in page["actions"]))

    def test_middle_rewrite_with_unchanged_anchors_invalidates_source_reference(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        aid = "f" * 32
        original = (
            json.dumps(dict(seq=1, act="note", padding="x" * 5000))
            + "\n"
            + json.dumps(dict(seq=2, act="action", action_id=aid, state="completed"))
            + "\n"
            + json.dumps(dict(seq=3, act="note", padding="y" * 5000))
            + "\n"
        )
        p.write_text(original, encoding="utf-8")
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 200
        )
        p.write_text(
            original.replace(aid, "0" * 32)
            + json.dumps(dict(seq=4, act="note"))
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 409
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + aid)[0], 404
        )

    def test_one_unverifiable_action_does_not_hide_other_actions(self):
        _, thread = self.call("POST")
        p = self.root / thread["id"] / "events.jsonl"
        rows = [
            dict(seq=i, act="action", action_id="1" * 32, state="running", startedAt=i)
            for i in range(1, 10)
        ]
        rows.append(dict(seq=10, act="action", action_id="2" * 32, state="completed"))
        p.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        code, page = self.call("GET", "/" + thread["id"] + "/evidence")
        self.assertEqual(code, 200, page)
        self.assertEqual(len(page["actions"]), 2)
        self.assertEqual(
            next(a for a in page["actions"] if a["id"] == "1" * 32)["state"], "unknown"
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + "1" * 32)[0], 409
        )
        self.assertEqual(
            self.call("GET", "/" + thread["id"] + "/evidence/" + "2" * 32)[0], 200
        )
