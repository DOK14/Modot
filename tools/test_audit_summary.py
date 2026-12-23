import json
import unittest
from unittest.mock import patch

from loop import audit_summary, review_notes
from tools.test_conversations import ConversationFixture


class AuditSummaryTests(ConversationFixture, unittest.TestCase):
    def test_stream_withholds_split_metadata_and_leaves_public_reply(self):
        suffix = review_notes.START + '[{"text":"完成检查","actions":["a1"]}]' + review_notes.END
        for boundary in range(len(suffix) + 1):
            observed = []
            stream = review_notes.PublicStream(lambda kind, text: observed.append(text))
            stream.add("text", "公开总结" + suffix[:boundary])
            stream.add("text", suffix[boundary:])
            stream.flush()
            self.assertEqual("".join(observed), "公开总结")
        self.assertEqual(review_notes.split("公开总结" + suffix), (
            "公开总结", [{"text": "完成检查", "actions": ["a1"]}],
        ))
        self.assertEqual(review_notes.split("公开总结" + review_notes.START + "{"), ("公开总结", []))
        # Mentioning the marker inside a Markdown fenced code block must NOT swallow the rest of the reply.
        fenced = "说明如下：\n```python\nSTART = '" + review_notes.START + "'\n```\n后面正文必须完整保留。"
        self.assertEqual(review_notes.split(fenced), (fenced, []))
        self.assertEqual(review_notes.split(fenced + "\n" + suffix), (
            fenced, [{"text": "完成检查", "actions": ["a1"]}],
        ))

    def test_misspelled_notes_stay_out_of_the_stream_and_fenced_examples_stay_visible(self):
        notes = '<harnes-review-notes>[{"text":"检查完成","actions":["a1"]}]</harnes-review-notes>'
        example = "示例\n```xml\n" + notes + "\n```\n示例之后的正文。"
        for boundary in range(len(notes) + 1):
            seen = []
            stream = review_notes.PublicStream(lambda kind, text: seen.append(text))
            stream.add("text", example + "\n" + notes[:boundary])
            stream.add("text", notes[boundary:])
            stream.flush()
            self.assertEqual("".join(seen), example + "\n")
        self.assertEqual(review_notes.split(example + "\n" + notes), (
            example, [{"text": "检查完成", "actions": ["a1"]}],
        ))
        for literal in (example, notes + "\n正文继续。", "<harnes-review-notes>示例</harnes-review-notes>",
                        '<harnes-review-notes>[{"text":"缺少动作列表"}]</harnes-review-notes>'):
            self.assertEqual(review_notes.split(literal), (literal, []))
            seen = []
            stream = review_notes.PublicStream(lambda kind, text: seen.append(text))
            for char in literal:
                stream.add("text", char)
            self.assertEqual("".join(seen), literal)
            stream.flush()
            self.assertEqual("".join(seen), literal)

    def test_inline_and_indented_code_remain_public_when_notes_follow(self):
        for name in ("harness-review-notes", "harnes-review-notes"):
            notes = f'<{name}>[{{"text":"检查完成","actions":["a1"]}}]</{name}>'
            example = f"例如 `<{name}>` 标签。\n\n    {notes}"
            self.assertEqual(review_notes.split(example), (example, []))
            self.assertEqual(review_notes.split(example.splitlines()[0]), (example.splitlines()[0], []))
            seen = []
            stream = review_notes.PublicStream(lambda kind, text: seen.append(text))
            for char in example + "\n\n" + notes:
                stream.add("text", char)
            self.assertEqual("".join(seen), example + "\n\n")
            self.assertEqual(review_notes.split(example + "\n\n" + notes)[0], example)

    def test_notes_reject_cross_round_and_distinguish_real_reviewer_check(self):
        _, thread = self.call("POST", body={"title": "审查摘要测试"})
        root = self.sv._resolve_sid(thread["id"])
        rows = [
            dict(act="action", run_id="old", role="reviewer", tool="read_action_evidence",
                 action_id="old-read", state="completed", args={}),
            dict(act="action", run_id="new", role="executor", tool="install_catalog_plugin",
                 action_id="install", state="completed", args={"catalog_id": "github"}),
            dict(act="action", run_id="new", role="reviewer", tool="run_project_check",
                 action_id="check", state="failed", args={"resource_id": "code"},
                 impact={"process": {"exitCode": 1}}),
            dict(act="say", run_id="new", role="reviewer", roleSummary=True,
                 attempt_id="attempt", text="有一项实测失败",
                 reviewNotes=[{"text": "失败退出", "actions": ["check"]},
                              {"text": "来自旧轮的声称", "actions": ["old-read"]}]),
        ]
        path = root / "events.jsonl"
        def write(items):
            path.write_text("".join(json.dumps(dict(row, seq=i), ensure_ascii=False) + "\n"
                                    for i, row in enumerate(items, 1)), encoding="utf8")
        write(rows)
        scope = {"revision": "read", "resources": [{"id": "code", "permission": "read"}]}
        with patch.object(audit_summary.projects, "scope", return_value=scope):
            summary = audit_summary.overview(thread["id"], {"run": ["new"]}, self.sv)
            reviewer = next(role for role in summary["roles"] if role["role"] == "reviewer")
            self.assertTrue(reviewer["independent"])
            self.assertEqual([note["basis"] for note in reviewer["notes"]], ["test", "unverified"])
            self.assertEqual(reviewer["notes"][1]["actions"], [])
        with patch.object(audit_summary.projects, "scope", return_value={"revision": "revoked", "resources": []}):
            summary = audit_summary.overview(thread["id"], {"run": ["new"]}, self.sv)
            reviewer = next(role for role in summary["roles"] if role["role"] == "reviewer")
            self.assertFalse(reviewer["independent"])
            self.assertEqual(reviewer["notes"][0]["basis"], "unverified")
            write([*rows, dict(act="role_phase", run_id="new", role="reviewer",
                               state="running", attempt_id="resumed")])
            summary = audit_summary.overview(thread["id"], {"run": ["new"]}, self.sv)
            reviewer = next(role for role in summary["roles"] if role["role"] == "reviewer")
            self.assertEqual(reviewer["notes"], [])
