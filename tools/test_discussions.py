"""A related discussion receives only human-confirmed text, never authority."""

import unittest
from pathlib import Path
from tools.test_conversations import ConversationFixture
from loop import discussions as D, workbench as W, projects


class DiscussionTests(ConversationFixture, unittest.TestCase):
    def test_project_association_is_bound_to_the_previewed_source(self):
        source = self.parent()
        old = projects.conversation(source)["projectId"]
        _, new = W.handle(
            "POST", "/api/v2/projects", {}, dict(name="different"), self.sv
        )
        W.change_registry(
            lambda data: data["threads"][source].update(projectId=new["id"])
        )
        before = len(W.registry()["threads"])
        with self.assertRaises(W.Problem) as error:
            D.create(
                source,
                dict(
                    background="explicit text",
                    associateProject=True,
                    expectedProjectId=old,
                ),
                self.sv,
            )
        self.assertEqual(error.exception.code, "project_changed")
        self.assertEqual(len(W.registry()["threads"]), before)

    def test_largest_escaped_background_is_readable_and_not_truncated(self):
        source = self.parent()
        for text in ('"' * D.MAX_BACKGROUND, "\0" * D.MAX_BACKGROUND):
            _, child = D.create(source, dict(background=text), self.sv)
            page = D.read(child["id"])
            self.assertEqual(page["totalChars"], len(text))
            self.assertEqual(page["text"], text[:4000])
            self.assertEqual(page["source"]["hash"], W.digest(text.encode("utf8")))

    def test_sidebar_cursor_reads_only_bounded_tail_and_never_counts_old_history(self):
        import json
        from unittest.mock import patch
        from loop import event_index

        source = self.parent()
        target = self.root / source / "events.jsonl"
        target.write_bytes(
            b"x" * (2 * 1024 * 1024)
            + b"\n"
            + json.dumps(dict(seq=9000, act="end")).encode()
            + b"\n"
        )
        opened = Path.open
        reads = []

        class ReadBudget:
            def __init__(self, stream):
                self.stream = stream

            def __getattr__(self, name):
                return getattr(self.stream, name)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.stream.close()

            def read(self, size=-1):
                reads.append(size)
                return self.stream.read(size)

        def instrument(path, *args, **kwargs):
            stream = opened(path, *args, **kwargs)
            return ReadBudget(stream) if path == target else stream

        with patch.object(Path, "open", instrument):
            self.assertEqual(D.event_cursor(self.root / source), 9000)
        self.assertTrue(reads)
        self.assertLessEqual(sum(reads), 8192)
        self.assertTrue(all(n > 0 for n in reads))
        with patch.object(
            event_index, "count", side_effect=AssertionError("unbounded scan")
        ):
            code, response = self.call("GET")
        self.assertEqual(code, 200)
        self.assertEqual(response["threads"][0]["eventCursor"], 9000)
        target.write_bytes(b"x" * 20000 + b"\n")
        self.assertIsNone(D.event_cursor(self.root / source))

    def parent(self):
        _, self.parent_thread = self.call("POST")
        _, p = W.handle(
            "POST", "/api/v2/projects", {}, dict(name="parent project"), self.sv
        )
        W.change_registry(
            lambda data: data["threads"][self.parent_thread["id"]].update(
                projectId=p["id"],
                resourceIds=[],
                execution=dict(
                    crew="l4", revision=1, maxTurns=20, modelCalls=60, charter="off"
                ),
                attachments={"parent-only": {"secret": "not copied"}},
            )
        )
        return self.parent_thread["id"]

    def test_related_discussion_has_frozen_text_but_no_grants_or_parent_runtime_changes(
        self,
    ):
        source = self.parent()
        before = W.registry()["threads"][source].copy()
        code, child = D.create(
            source,
            dict(
                background="用户明确选中的背景", title="related", associateProject=True
            ),
            self.sv,
        )
        self.assertEqual(code, 200)
        item = projects.conversation(child["id"])
        self.assertEqual(item["projectId"], before["projectId"])
        self.assertEqual(item.get("resourceIds", []), [])
        self.assertNotIn("attachments", item)
        self.assertNotIn("execution", item)
        self.assertEqual(W.registry()["threads"][source], before)
        snapshot = D.read(child["id"])
        self.assertEqual(snapshot["text"], "用户明确选中的背景")
        self.assertEqual(snapshot["source"]["conversationId"], source)
        directory = Path(W.workspace(item["workspaceId"])["path"])
        prepared = projects.prepare_turn(self.root / child["id"], "我的新问题")
        self.assertIn("用户明确选中的背景", prepared)
        self.assertNotIn("not copied", prepared)
        self.assertTrue(directory.is_relative_to(W.home() / "conversations"))

    def test_independent_discussion_does_not_inherit_project_by_default(self):
        source = self.parent()
        _, child = D.create(source, dict(background="only text"), self.sv)
        self.assertIsNone(child["projectId"])
        self.assertEqual(projects.scope(child["id"])["resources"], [])

    def test_changed_background_is_reported_instead_of_silent_context_injection(self):
        source = self.parent()
        _, child = D.create(source, dict(background="retained text"), self.sv)
        item = projects.conversation(child["id"])
        root = Path(W.workspace(item["workspaceId"])["path"])
        (root / "discussion-background.json").write_text("{}", encoding="utf8")
        with self.assertRaises(W.Problem):
            D.read(child["id"])
        with self.assertRaises(W.Problem):
            projects.prepare_turn(self.root / child["id"], "hello")

    def test_oversized_or_unconfirmed_source_is_never_silently_truncated(self):
        source = self.parent()
        for body in (
            {"background": "中" * 20000},
            {"background": []},
            {"background": "ok", "associateProject": "yes"},
        ):
            with self.assertRaises(W.Problem):
                D.create(source, body, self.sv)


if __name__ == "__main__":
    unittest.main()
