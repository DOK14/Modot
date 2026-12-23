"""Model-only pagination of retained historical action output."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from loop import (context_manager, context_view, evidence, history_compaction, projects,
                  tool_results, tool_spill, workbench as W)
from loop.context_inspection import request_owner
from loop.executor_core import ExecutorCore
from loop.loop import _tool_result_message, run
from loop.provider import OpenAICompatProvider
from loop.session import Session
from loop.tools import current_call, default_registry, reset_call, set_call
from tools import test_history_retrieval as history
from tools.test_conversations import ConversationFixture


class EvidencePageBudgetTests(ConversationFixture, unittest.TestCase):
    fixture = history.HistoryTests.fixture

    def source(self, _payload):
        return history.HistoryTests.source(self, {"text": self.body})

    def prepare(self, body, **event):
        self.body = body
        thread, self.aid, root = self.fixture(**event)
        self.ident = thread["id"]
        self.directory = self.root / self.ident
        self.file = self.directory / "evidence-output" / (self.aid + ".json")
        self.raw = self.file.read_bytes()
        self.workspace = Path(root)
        self.registry = default_registry(self.workspace)
        tool_results.install_native_contracts(self.registry)
        self.reader = self.registry.get("read_action_evidence")

    def read(self, share=None, **params):
        owner = dict(current_call(), toolCallId="lookup-1", actionId="b" * 32)
        if share is not None:
            owner["evidenceInputTokens"] = share
        args = dict(action_id=self.aid, run_id="run", **params)
        token = set_call(owner)
        try:
            receipt = self.reader(args)
        finally:
            reset_call(token)
        job = dict(name=self.reader.name, tool=self.reader, args=args, action_id=owner["actionId"],
                   cid=owner["toolCallId"])
        message, _ = _tool_result_message(job, receipt, session=None, turn=1, run_id=owner["runId"],
                                          native=True, registry=self.registry, record=lambda *a, **kw: None)
        page = json.loads(message.content)
        self.assertTrue(page["historicalEvidence"])
        self.assertNotIn("spill", page)
        self.assertEqual(page["text"], receipt["text"])
        if share:
            self.assertLessEqual(history_compaction._cold_token_bound([message.to_dict()], []), share)
        return page

    def test_roomy_model_reads_46kb_once_and_ui_keeps_original_pages(self):
        self.prepare("A" * 23000 + ' "check" ' + "B" * 23000)
        original = (self.directory / "events.jsonl").read_bytes()
        page = self.read(64000)
        self.assertFalse(page["hasMore"])
        self.assertEqual(page["next"], len(self.raw))
        self.assertEqual(page["text"].encode(), self.raw)
        self.assertEqual(page["source"]["actionId"], self.aid)
        self.assertTrue(page["complete"])
        excerpt = json.loads(context_view._resume_page(page.copy(), self.reader.result_page))
        self.assertTrue(excerpt["modelExcerpt"])
        self.assertEqual(excerpt["source"], page["source"])
        self.assertEqual(excerpt["next"], len(excerpt["text"].encode()))
        self.assertTrue(excerpt["hasMore"])
        rest = self.read(64000, after=excerpt["next"], evidence_revision=excerpt["evidenceRevision"])
        self.assertEqual((excerpt["text"] + rest["text"]).encode(), self.raw)
        seen = json.loads(context_view._resume_page(excerpt.copy(), self.reader.result_page, delivered=True))
        self.assertEqual(seen["next"], excerpt["next"])
        self.assertIn("先前请求已收到", seen["excerptNotice"])
        self.assertEqual(self.read()["next"], 4000)
        self.assertEqual(self.read(0)["next"], 4000)
        self.assertEqual(evidence.output(self.ident, self.aid, 0, self.sv)["next"], 4000)
        self.assertEqual(self.file.read_bytes(), self.raw)
        self.assertEqual((self.directory / "events.jsonl").read_bytes(), original)

    def test_changing_share_prices_escapes_and_preserves_original_byte_cursors(self):
        self.prepare('a"界\\😀\n' * 7200)
        page = self.read(3000)
        version = page["evidenceRevision"]
        self.assertTrue(page["hasMore"])
        combined = page["text"].encode()
        sizes = [len(combined)]
        for share in (12000, 120000, 120000):
            if not page["hasMore"]:
                break
            self.assertEqual(page["next"], len(combined))
            page = self.read(share, after=page["next"], evidence_revision=version, view="raw")
            self.assertEqual(page["evidenceRevision"], version)
            piece = page["text"].encode()
            self.assertGreater(len(piece), 0)
            self.assertLessEqual(len(piece), tool_spill.PAGE_BYTES)
            sizes.append(len(piece))
            combined += piece
        self.assertLess(sizes[0], sizes[1])
        self.assertLess(sizes[1], sizes[2])
        self.assertFalse(page["hasMore"])
        self.assertEqual(page["next"], len(self.raw))
        self.assertEqual(combined, self.raw)

    def test_large_page_keeps_revision_scope_and_utf8_guards(self):
        from loop.work_folders import conversation_resource

        resource = conversation_resource()
        self.prepare("😀" * 18000, tool="run_project_check", args=dict(resource_id=resource["id"]))
        W.change_registry(lambda data: data["threads"][self.ident].update(
            workResource=resource, resourceIds=[resource["id"]]))
        projects.snapshot(self.ident)
        page = self.read(90000)
        self.assertTrue(page["hasMore"])
        self.assertGreater(page["next"], 4000)
        self.assertLessEqual(page["next"], tool_spill.PAGE_BYTES)
        with self.assertRaises(W.Problem) as stale:
            self.read(90000, after=page["next"], evidence_revision="wrong")
        self.assertEqual(stale.exception.code, "evidence_changed")
        with self.assertRaises(W.Problem) as cursor:
            self.read(90000, after=page["next"] + 1, evidence_revision=page["evidenceRevision"])
        self.assertEqual(cursor.exception.code, "invalid_cursor")
        W.change_registry(lambda data: data["threads"][self.ident].update(
            workResource=dict(resource, permission="none")))
        with self.assertRaises(W.Problem) as revoked:
            self.read(90000, after=page["next"], evidence_revision=page["evidenceRevision"])
        self.assertEqual(revoked.exception.code, "resource_denied")

    def replay(self, count, *, measured=True, window=131072, used=16000, user_limit=0, follow_pages=False):
        # Distinct source positions expose skipped or duplicated middle sections.
        self.prepare("".join(f"line{i:05d}|" for i in range(4600)))
        session = Session(self.directory)
        session.run_id = W.RT.register(self.directory, os.getpid())["run_id"]
        session.task_input = dict(id="history", revision=1, kind="new")
        session.context_scope = projects.snapshot(self.ident)
        provider = OpenAICompatProvider(base_url="http://127.0.0.1:1/v1", api_key="fixture", model="test")
        provider.max_tokens = 32768
        session.context_user_limit = user_limit
        context_manager.bind_capacity(session, provider, window)
        core = ExecutorCore(session, self.workspace)
        core.install(self.registry)
        requests = []
        pages = []

        def respond(request, should_stop=None):
            payload = json.loads(request.data)
            context_manager.validate_pairs(payload["messages"])
            requests.append(payload)
            if follow_pages and len(requests) > 2:
                # Follow only what actually reached the model, after any local compaction.
                msg = next(m for m in reversed(payload["messages"]) if m["role"] == "tool")
                pages.append(json.loads(msg["content"]))
            if len(requests) == 1:
                name, args = "use_tool_group", dict(group="history")
            elif len(requests) == 2 or (pages and pages[-1]["hasMore"]):
                name, args = "read_action_evidence", dict(action_id=self.aid, run_id="run")
                if pages:
                    args.update(after=pages[-1]["next"], evidence_revision=pages[-1]["evidenceRevision"])
            else:
                return dict(choices=[dict(message=dict(role="assistant", content="Done."), finish_reason="stop")])
            call_id = f"{name}-{len(requests)}" if follow_pages else name
            calls = [dict(id=f"{call_id}-{i}", type="function", function=dict(name=name, arguments=json.dumps(args)))
                     for i in range(count if len(requests) == 2 else 1)]
            usage = dict(prompt_tokens=used) if measured or len(requests) == 1 else {}
            return dict(choices=[dict(message=dict(role="assistant", tool_calls=calls), finish_reason="tool_calls")],
                        usage=usage)

        with request_owner(session, "executor"), patch.object(provider, "_once", side_effect=respond):
            outcome = run("Read prior receipts.", provider, self.registry, lambda: dict(ok=True),
                          session=session, execution_core=core, executor_only=True, max_turns=20 if follow_pages else 3)
        self.assertEqual(outcome["status"], "success", outcome)
        if follow_pages:
            return pages
        self.assertEqual(len(requests), 3)
        batch = requests[-1]["messages"][-(count + 1):]
        self.assertEqual(batch[0]["role"], "assistant")
        if measured:
            from loop.input_budget import input_limit
            limit = input_limit(context_manager.capacity_for(session, provider),
                                context_manager.model_window(session, provider), requests[1]["max_tokens"])
            self.assertLessEqual(history_compaction._cold_token_bound(batch, []), limit - used)
        return [json.loads(msg["content"]) for msg in batch[1:]]

    def test_single_native_call_uses_measured_headroom(self):
        page, = self.replay(1)
        self.assertFalse(page["hasMore"])
        self.assertEqual(page["text"].encode(), self.raw)

    def test_tighter_user_limit_keeps_the_new_page_whole_through_its_wire_cursor(self):
        # At the user's input cap the cold-input guard also charges framing.
        # A page using up that reserve would be excerpted before first delivery.
        page, = self.replay(1, window=500000, user_limit=131072, used=90000)
        self.assertGreater(page["next"], 39000)
        self.assertFalse(page.get("modelExcerpt"))
        self.assert_contiguous_delivery(page)

    def test_pressure_before_first_delivery_does_not_skip_the_middle_of_a_new_page(self):
        page, = self.replay(1, window=500000, user_limit=131072, used=100000)
        self.assert_contiguous_delivery(page)

    def test_repeated_pressure_can_follow_every_wire_cursor_to_the_end(self):
        pages = self.replay(1, window=500000, user_limit=131072, used=102000, follow_pages=True)
        self.assertEqual(len(self.raw), 46012)
        self.assertGreater(len(pages), 1)
        combined = bytearray()
        for page in pages:
            self.assertEqual(page["evidenceRevision"], pages[0]["evidenceRevision"])
            self.assertGreater(page["next"], len(combined))
            self.assertEqual(page["text"].encode(), self.raw[len(combined):page["next"]])
            combined.extend(page["text"].encode())
            self.assertEqual(page["next"], len(combined))
        self.assertFalse(pages[-1]["hasMore"])
        self.assertEqual(combined, self.raw)
        self.assertEqual(self.file.read_bytes(), self.raw)

    def assert_contiguous_delivery(self, page):
        self.assertTrue(page["hasMore"])
        self.assertGreater(page["next"], 0)
        self.assertEqual(page["next"], len(page["text"].encode()))
        self.assertEqual(page["text"].encode(), self.raw[:page["next"]])
        tail = self.read(64000, after=page["next"], evidence_revision=page["evidenceRevision"])
        self.assertFalse(tail["hasMore"])
        self.assertEqual((page["text"] + tail["text"]).encode(), self.raw)

    def test_parallel_native_calls_share_one_remaining_window(self):
        pages = self.replay(2)
        self.assertEqual(pages[0]["next"], pages[1]["next"])
        for page in pages:
            self.assertTrue(page["hasMore"])
            self.assertGreater(page["next"], len(self.raw) // 2)
            self.assertEqual(page["text"].encode(), self.raw[:page["next"]])

    def test_missing_usage_does_not_reuse_previous_turns_budget(self):
        page, = self.replay(1, measured=False)
        self.assertEqual(page["next"], 4000)
        self.assertTrue(page["hasMore"])
