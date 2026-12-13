"""Exercise history retirement at the provider and authorized read boundaries."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import context_archive, context_manager, history_compaction, projects, workbench
from loop.context_inspection import request_owner
from loop.provider import Msg, OpenAICompatProvider, Reply
from tools.test_conversations import ConversationFixture


class HistoryGroupRetirementTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        _, thread = self.call("POST", body={"workFolder": True})
        self.ident = thread["id"]
        self.directory = self.root / self.ident
        self.project = workbench.workspace(projects.conversation(self.ident)["workspaceId"])["path"]
        scope = projects.snapshot(self.ident)
        self.resource = scope["resources"][0]["id"]
        self.events = []
        self.session = SimpleNamespace(dir=self.directory, run_id="a" * 32,
            executor_core=object(), context_scope=scope, task_input={"id": "same-task"},
            emit=lambda act, **fields: self.events.append(dict(act=act, **fields)))
        self.provider = OpenAICompatProvider(base_url="http://127.0.0.1:1/v1",
            api_key="fixture", model="fixture")
        self.provider.max_tokens = 256
        self.provider.count_input_tokens = lambda body: history_compaction.measure(body)["tokens"]
        context_manager.bind_capacity(self.session, self.provider, 12000)

    def reads(self, label, count, size=7900):
        calls, replies = [], []
        for i in range(count):
            ident = f"{label}-{i}"
            path = ident + ".py"
            args = json.dumps(dict(resource_id=self.resource, path=path))
            calls.append(dict(id=ident, type="function", function=dict(name="inspect_code", arguments=args)))
            content = dict(ok=True, text=(ident + "\n") + "x" * size, revision=ident,
                path=path, startLine=1, endLine=1, hasMore=False,
                _harnessEvidence=dict(actionId=f"{count * 100 + i:032x}", runId=self.session.run_id))
            replies.append(Msg("tool", json.dumps(content), tool_call_id=ident))
        return [Msg("assistant", "Read the previous source pages.", tool_calls=calls), *replies]

    def source(self):
        failed = dict(id="failed-check", type="function", function=dict(name="run_project_check",
            arguments=json.dumps(dict(resource_id=self.resource, script="fixture"))))
        pending = dict(id="pending-check", type="function", function=dict(name="read_check_output",
            arguments=json.dumps(dict(resource_id=self.resource, process_id="pending"))))
        return [
            Msg("system", "Current instructions."), Msg("user", "Preserve the current failure and pending check."),
            *self.reads("oldest", 5), *self.reads("later", 1),
            Msg("assistant", "", tool_calls=[failed]),
            Msg("tool", '{"ok":false,"error":"CURRENT_FAILURE"}', tool_call_id=failed["id"]),
            Msg("assistant", "", tool_calls=[pending]),
            Msg("tool", '{"ok":true,"state":"running","operationId":"PENDING_CHECK"}', tool_call_id=pending["id"]),
            Msg("user", "Continue with the pending check and keep the failure."),
        ]

    def test_no_gain_retires_the_oldest_complete_batch_and_keeps_live_evidence(self):
        messages = self.source()
        untouched = [m.dump() for m in deepcopy(messages)]
        sent = []

        def stream(request, should_stop=None):
            sent.append(json.loads(request.data))
            yield b'data: {"choices":[{"delta":{"content":"continued"},"finish_reason":"stop"}]}'
            yield b'data: [DONE]'

        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("expanded " * 30000)) as summarize, \
                patch.object(self.provider, "_iter_lines", side_effect=stream):
            self.assertEqual(self.provider.chat_stream(messages, []).text, "continued")

        summarize.assert_called_once()
        self.assertEqual(len(sent), 1)
        model = sent[0]["messages"]
        context_manager.validate_pairs(model)
        visible = json.dumps(model)
        self.assertNotIn("oldest-", visible)
        self.assertIn("later-0", visible)
        self.assertIn("CURRENT_FAILURE", visible)
        self.assertIn("PENDING_CHECK", visible)
        self.assertIn(messages[1].content, visible)
        self.assertIn(messages[-1].content, visible)
        self.assertEqual(untouched, [m.dump() for m in messages])
        completed = next(row for row in self.events if row["act"] == "context_compaction"
                         and row["state"] == "completed")
        archive = context_archive.read_checkpoint(self.directory, projects.conversation(self.ident),
            completed["checkpointId"], 3, content_field="text", role="executor", root=self.project)
        self.assertTrue(archive["text"].startswith('"oldest-0\\n'))

    def test_resume_keeps_retired_rows_out_after_scope_revocation(self):
        from loop.tools import reset_call, set_call

        messages = self.source()
        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("expanded " * 30000)):
            first = context_manager.prepare(self.provider, self.provider._body(messages, []))
        ref = next(row["checkpointId"] for row in self.events if row["act"] == "context_compaction"
                   and row["state"] == "completed")
        token = set_call(dict(sessionId=self.ident, runId="b" * 32, role="executor"))
        self.addCleanup(reset_call, token)
        with patch("loop.code_service.RuntimeView._resolve_sid", side_effect=self.sv._resolve_sid):
            original = context_archive.tool_read(self.project, ref, 3)
            self.assertIn("oldest-0", original["text"])
            self.assertTrue(original["hasMore"])
            workbench.change_registry(lambda data: data["threads"][self.ident].update(resourceIds=[]))
            with self.assertRaises(workbench.Problem) as denied:
                context_archive.tool_read(self.project, ref, 3, original["nextOffset"], original["messageVersion"])
            self.assertEqual(denied.exception.code, "resource_denied")
        resumed = SimpleNamespace(dir=self.directory, run_id="b" * 32,
            executor_core=object(), context_scope=projects.snapshot(self.ident), task_input=self.session.task_input,
            emit=self.session.emit)
        context_manager.bind_capacity(resumed, self.provider, 12000)
        follow_up = self.provider._body([*messages, Msg("user", "Continue with the same pending check.")], [])
        with request_owner(resumed, "executor"), patch.object(self.provider, "chat") as summarize:
            actual = context_manager.prepare(self.provider, follow_up)
        summarize.assert_not_called()
        context_manager.validate_pairs(actual["messages"])
        self.assertNotIn("oldest-", json.dumps(actual))
        self.assertNotIn(ref, json.dumps(actual))
        self.assertIn("当前不可回读", json.dumps(actual, ensure_ascii=False))
        self.assertEqual(first["messages"][-1]["content"], messages[-1].content)

    def test_checkpoint_write_failure_leaves_the_original_batch_and_sends_no_candidate(self):
        messages = self.source()
        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("expanded " * 30000)), \
                patch.object(self.provider, "_iter_lines") as stream, \
                patch("loop.context_manager.atomic_json", side_effect=OSError("fixture disk failure")):
            with self.assertRaisesRegex(context_manager.ContextBlocked, "检查点未能持久保存"):
                self.provider.chat_stream(messages, [])
        stream.assert_not_called()
        self.assertFalse((self.directory / "context-work-summary.json").exists())
        self.assertFalse(any(row.get("state") == "completed" for row in self.events))
        self.assertEqual(messages[2].tool_calls[0]["id"], "oldest-0")

    def test_successful_summary_precedes_retirement(self):
        messages = [Msg("system", "Current instructions."), Msg("user", "Read the project.")]
        for i in range(9):
            messages.extend(self.reads("past-" + str(i), 1))
        messages.append(Msg("user", "Continue."))
        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("Small historical checkpoint.")):
            result = context_manager.prepare(self.provider, self.provider._body(messages, []))
        completed = next(row for row in self.events if row["act"] == "context_compaction"
                         and row["state"] == "completed")
        self.assertEqual(completed["strategy"], "effective-work-checkpoint")
        self.assertNotIn("[model-context:retired-history]", json.dumps(result))

    def test_full_last_batch_resumes_from_receipts_without_a_new_user_turn(self):
        # One assistant call group, including a history lookup and an action
        # that must not be run again. There is no older group to retire.
        batch = self.reads("inventory", 2, 44000)
        for msg in batch[1:]:
            item = json.loads(msg.content)
            item["text"] += "\nLAST_STORE"
            item["endLine"] = 510
            item["definition"] = dict(name="load_inventory", complete=True)
            msg.content = json.dumps(item)
        for ident, name, value in (
            ("lookup", "read_action_evidence", dict(ok=True, text="Earlier store: A-6")),
            ("saved", "edit_code", dict(ok=True, revision="WRITTEN_ONCE")),
            ("failed", "run_project_check", dict(ok=False, error="CHECK_FAILED")),
        ):
            batch[0].tool_calls.append(dict(id=ident, type="function", function=dict(name=name, arguments="{}")))
            batch.append(Msg("tool", json.dumps(value), tool_call_id=ident))
        current = "Finish inventory, without redoing the edits."
        messages = [Msg("system", "Keep the file contents intact."),
                    Msg("user", current, context_parts=(("currentSend", current),)), *batch]
        original = [m.dump() for m in deepcopy(messages)]
        sent = []

        def stream(request, should_stop=None):
            sent.append(json.loads(request.data))
            yield b'data: {"choices":[{"delta":{"content":"continued"},"finish_reason":"stop"}]}'
            yield b'data: [DONE]'

        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("Previous inventory.")), \
                patch.object(self.provider, "_iter_lines", side_effect=stream):
            self.assertEqual(self.provider.chat_stream(messages, []).text, "continued")
        self.assertEqual(len(sent), 1)
        model = sent[0]["messages"]
        context_manager.validate_pairs(model)
        self.assertEqual([m["content"] for m in model if m["role"] == "user"], [messages[1].content])
        self.assertEqual([m["tool_calls"] for m in model if m.get("tool_calls")], [batch[0].tool_calls])
        replies = {m["tool_call_id"]: m["content"] for m in model if m["role"] == "tool"}
        for msg in batch[1:3]:
            value = json.loads(replies[msg.tool_call_id])
            self.assertTrue(value["modelExcerpt"])
            self.assertEqual(value["definition"], dict(name="load_inventory", complete=False))
            self.assertIn("LAST_STORE", value["text"])
            self.assertIn("read_action_evidence", value["excerptNotice"])
            self.assertEqual(value["readOriginal"], dict(run_id=value["_harnessEvidence"]["runId"],
                                                       action_id=value["_harnessEvidence"]["actionId"], view="raw"))
            self.assertEqual(value["_harnessEvidence"], json.loads(msg.content)["_harnessEvidence"])
            self.assertEqual((value["path"], value["endLine"]), (msg.tool_call_id + ".py", 510))
        for msg in batch[3:]:
            self.assertEqual(replies[msg.tool_call_id], msg.content)
        self.assertEqual(original, [m.dump() for m in messages])
        checkpoint, = (self.directory / "context-checkpoints").glob("cp-*.json")
        record = json.loads(checkpoint.read_text(encoding="utf8"))
        self.assertEqual([m["content"] for m in record["original"]["messages"] if m["role"] == "tool"],
                         [m.content for m in batch[1:]])
        self.assertFalse(any(e["act"] == "context_blocked" for e in self.events))
        resumed = SimpleNamespace(dir=self.directory, run_id="b" * 32,
            executor_core=object(), context_scope=projects.snapshot(self.ident), task_input=self.session.task_input,
            emit=self.session.emit)
        context_manager.bind_capacity(resumed, self.provider, 12000)
        with request_owner(resumed, "executor"):
            reopened = context_manager.prepare(self.provider, self.provider._body(messages, []))
        self.assertEqual(replies, {m["tool_call_id"]: m["content"] for m in reopened["messages"] if m["role"] == "tool"})
        self.assertEqual(len(list(checkpoint.parent.glob("cp-*.json"))), 1)

    def test_large_history_excerpt_points_back_to_original_action(self):
        from loop import context_view
        original = dict(actionId="c" * 32, runId="d" * 32)
        lookup = dict(actionId="a" * 32, runId="b" * 32)
        text = "record " * 6800
        page = dict(ok=True, historicalEvidence=True, source=original, text=text,
                    format="model-json-v1", next=len(text), hasMore=False, complete=True,
                    evidenceRevision="e" * 64, _harnessEvidence=lookup)
        args = dict(view="formatted", action_id=original["actionId"], run_id=original["runId"])
        call = dict(id="view", type="function",
                    function=dict(name="read_action_evidence", arguments=json.dumps(args)))
        current = "Read the earlier result."
        body = self.provider._body([Msg("system", "Keep the original evidence."),
            Msg("user", current, context_parts=(("currentSend", current),)),
            Msg("assistant", "", tool_calls=[call]), Msg("tool", json.dumps(page), tool_call_id="view")], [])
        self.assertEqual(context_view.prune_long_results(body), body)
        with request_owner(self.session, "executor"):
            result = context_manager.prepare(self.provider, body)
        short = json.loads(result["messages"][-1]["content"])
        self.assertTrue(short["modelExcerpt"])
        self.assertFalse(short["complete"])
        self.assertLess(len(short["text"]), len(text))
        self.assertEqual(short["source"], original)
        self.assertEqual(short["_harnessEvidence"], lookup)
        self.assertEqual(short["next"], len(text))
        self.assertEqual(json.loads(body["messages"][-1]["content"]), page)

    def test_local_space_recovery_skips_summary_even_with_an_eligible_older_prefix(self):
        # An earlier, complete tool group made a summary possible. The old
        # order paid for it before testing whether a shortened page sufficed.
        context_manager.bind_capacity(self.session, self.provider, 64000)
        self.provider.count_input_tokens = lambda body: sum(len(m.get("content") or "") for m in body["messages"])
        messages = [Msg("system", "Read in order."), Msg("user", "Inventory."),
                    *self.reads("past", 1, 44000), *self.reads("fresh", 1, 24000)]
        original = self.provider._body(messages, [])
        with request_owner(self.session, "executor"), patch.object(self.provider, "chat") as summarize:
            result = context_manager.prepare(self.provider, original)
        summarize.assert_not_called()
        self.assertTrue(json.loads(result["messages"][3]["content"])["modelExcerpt"])
        self.assertEqual(result["messages"][-1], original["messages"][-1])
        self.assertNotIn("modelExcerpt", original["messages"][3]["content"])
        self.assertFalse(any(e["act"] == "context_summary_usage" for e in self.events))

    def test_only_a_previously_delivered_page_can_be_reduced_to_its_range(self):
        context_manager.bind_capacity(self.session, self.provider, 64000)
        self.provider.count_input_tokens = lambda body: sum(len(m.get("content") or "") for m in body["messages"])
        prefix = [Msg("system", "Read."), Msg("user", "Inventory."), *self.reads("past", 1, 42000)]
        with request_owner(self.session, "executor"):
            initial = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            context_manager.record_usage(self.provider, initial, {"prompt_tokens": 39000})
            result = context_manager.prepare(self.provider, self.provider._body(
                [*prefix, *self.reads("fresh", 1, 47000)], []))
        short = json.loads(result['messages'][3]['content'])
        self.assertIn("先前请求已收到", short["excerptNotice"])
        self.assertNotIn("readOriginal", short)
        self.assertTrue(short["modelExcerpt"])
        self.assertNotIn("modelExcerpt", result["messages"][-1]["content"])

    def test_answer_without_usage_still_confirms_the_actual_file_pages(self):
        context_manager.bind_capacity(self.session, self.provider, 64000)
        self.provider.count_input_tokens = lambda body: sum(len(m.get("content") or "") for m in body["messages"])
        prefix = [Msg("system", "Read."), Msg("user", "Inventory.")]
        with request_owner(self.session, "executor"):
            first = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            context_manager.record_usage(self.provider, first, {"prompt_tokens": 500})
            previous = [*prefix, *self.reads("old", 1, 42000)]
            answered = context_manager.prepare(self.provider, self.provider._body(previous, []))
            context_manager.record_usage(self.provider, answered, {})
            self.assertIsNone(self.session._evidence_input_headroom)
            self.assertEqual(context_manager.dialogue_meter_for(self.provider)["messages"],
                             [context_manager.fingerprint(m) for m in first["messages"]])
            result = context_manager.prepare(self.provider, self.provider._body(
                [*previous, *self.reads("new", 1, 47000)], []))
        self.assertIn("先前请求已收到", json.loads(result['messages'][3]['content'])["excerptNotice"])
        self.assertNotIn("modelExcerpt", result["messages"][-1]["content"])

    def test_128k_recovery_preserves_newest_full_page_when_it_fits(self):
        context_manager.bind_capacity(self.session, self.provider, 500000)
        self.session.context_user_limit = 131072
        del self.provider.count_input_tokens
        current = "Continue the inventory."
        prefix = [Msg("system", "Inventory."), Msg("user", current, context_parts=(("currentSend", current),))]
        batch = self.reads("batch", 2, 45000)
        with request_owner(self.session, "executor"):
            previous = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            context_manager.record_usage(self.provider, previous, {"prompt_tokens": 48000})
            result = context_manager.prepare(self.provider, self.provider._body([*prefix, *batch], []))
        completed, = [e for e in self.events if e["act"] == "context_compaction" and e["state"] == "completed"]
        self.assertEqual(completed["strategy"], "resume-from-receipts")
        self.assertTrue(json.loads(result["messages"][-2]["content"])["modelExcerpt"])
        self.assertEqual(result["messages"][-1]["content"], batch[-1].content)

    def test_old_excerpts_yield_to_two_fresh_files_before_either_is_cut(self):
        from loop import context_view

        context_manager.bind_capacity(self.session, self.provider, 64000)
        self.provider.count_input_tokens = lambda body: sum(len(m.get("content") or "") for m in body["messages"])
        previous = self.reads("past", 4, 10000)
        for index, msg in enumerate(previous[1:]):
            page = json.loads(msg.content)
            page.update(text="first" * 120 + "\n" + page["text"] + "\n" + "last" * 150, endLine=4)
            # Two pages were shortened on a previous round. One had only
            # ever reached the model as an excerpt with its original locator.
            msg.content = (context_view._resume_page(page, "code", delivered=index == 0)
                           if index < 2 else json.dumps(page))
        prefix = [Msg("system", "Read."), Msg("user", "Inventory."), *previous]
        newer = self.reads("fresh", 2, 24200)
        with request_owner(self.session, "executor"), patch.object(self.provider, "chat") as summarize:
            initial = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            context_manager.record_usage(self.provider, initial, {"prompt_tokens": 22000})
            result = context_manager.prepare(self.provider, self.provider._body([*prefix, *newer], []))
        summarize.assert_not_called()
        context_manager.validate_pairs(result["messages"])
        self.assertEqual([m["content"] for m in result["messages"][-2:]], [m.content for m in newer[1:]])
        old = [json.loads(m["content"]) for m in result["messages"][3:7]]
        self.assertEqual(old[1]["readOriginal"], json.loads(previous[2].content)["readOriginal"])
        self.assertNotIn("先前请求已收到这页内容", old[1]["excerptNotice"])
        for page, original in zip(old, previous[1:]):
            for field in ("startLine", "endLine", "revision", "_harnessEvidence"):
                self.assertEqual(page[field], json.loads(original.content)[field])

    def test_delivered_batch_yields_space_to_two_full_files_and_keeps_continuation(self):
        from loop import evidence_ranges

        context_manager.bind_capacity(self.session, self.provider, 64000)
        self.provider.count_input_tokens = lambda body: sum(len(m.get('content') or '') for m in body['messages'])
        items = [dict(ok=True, source=dict(actionId=f'{n:032x}', runId='old'), path=f'file-{n}',
                      lineRanges=[[1, 8]], evidenceRevision='v' * 64, next=2600, hasMore=(n == 0),
                      text='a' * 2600) for n in range(6)]
        items.append(dict(ok=False, code='resource_denied', source=dict(actionId='denied', runId='old')))
        args = dict(view='head', run_id='old', items=[dict(action_id=i['source']['actionId']) for i in items])
        call = dict(id='heads', type='function', function=dict(name='read_action_evidence', arguments=json.dumps(args)))
        batch = dict(ok=True, historicalEvidence=True, format=evidence_ranges.FORMAT, items=items,
                     view='head', text='Selections.', next=7, hasMore=False, evidenceRevision='m' * 64)
        prefix = [Msg('system', 'Read.'), Msg('user', 'Check files.'), Msg('assistant', '', tool_calls=[call]),
                  Msg('tool', json.dumps(batch), tool_call_id='heads')]
        fresh = self.reads('new', 2, 24200)
        with request_owner(self.session, 'executor'), patch.object(self.provider, 'chat') as summarize:
            first = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            self.assertEqual(json.loads(first['messages'][-1]['content']), batch)
            context_manager.record_usage(self.provider, first, {'prompt_tokens': 20000})
            result = context_manager.prepare(self.provider, self.provider._body([*prefix, *fresh], []))
        summarize.assert_not_called()
        context_manager.validate_pairs(result['messages'])
        self.assertEqual([m['content'] for m in result['messages'][-2:]], [m.content for m in fresh[1:]])
        old = json.loads(result['messages'][3]['content'])
        self.assertTrue(old['modelExcerpt'])
        self.assertEqual(old['items'][0], {k: v for k, v in items[0].items() if k != 'text'})
        self.assertEqual(old['items'][1]['actionId'], items[1]['source']['actionId'])
        self.assertEqual(old['items'][-1], items[-1])
        self.assertEqual(json.loads(prefix[-1].content), batch)

    def test_six_history_heads_share_the_space_left_by_two_full_new_files(self):
        self.assert_history_shares_space('raw')

    def test_six_selected_ranges_share_space_without_displacing_new_files(self):
        self.assert_history_shares_space('head')

    def assert_history_shares_space(self, view):
        from loop import evidence_ranges

        context_manager.bind_capacity(self.session, self.provider, 500000)
        self.session.context_user_limit = 131072
        del self.provider.count_input_tokens
        current = "Check the previous receipts and the next two files."
        prefix = [Msg("system", "Inventory."), Msg("user", current, context_parts=(("currentSend", current),))]
        files = self.reads("fresh", 2, 45000)
        calls, pages = [], []
        raw = '原始记录/abc' * 1500
        end = len(raw.encode())
        for i in range(6):
            source = dict(actionId=f"{i:032x}", runId=self.session.run_id)
            args = dict(action_id=source["actionId"], run_id=source["runId"], view=view)
            calls.append(dict(id=f"h{i}", type="function", function=dict(
                name="read_action_evidence", arguments=json.dumps(args))))
            value = dict(ok=True, historicalEvidence=True, source=source, text=raw, bytes=end,
                         next=end, hasMore=False, complete=True, evidenceRevision="e" * 64)
            if view == 'head':
                value.update(format=evidence_ranges.FORMAT, view=view, lineRanges=[[1, 1]])
            pages.append(Msg("tool", json.dumps(value, ensure_ascii=False), tool_call_id=f"h{i}"))
        files[0].tool_calls[:0] = calls
        batch = [files[0], *pages, *files[1:]]
        with request_owner(self.session, "executor"):
            previous = context_manager.prepare(self.provider, self.provider._body(prefix, []))
            context_manager.record_usage(self.provider, previous, {"prompt_tokens": 24000})
            result = context_manager.prepare(self.provider, self.provider._body([*prefix, *batch], []))
        context_manager.validate_pairs(result["messages"])
        self.assertEqual([m["content"] for m in result["messages"][-2:]], [m.content for m in files[1:]])
        for message in result["messages"][-8:-2]:
            page = json.loads(message["content"])
            self.assertTrue(page["hasMore"])
            self.assertGreater(page["next"], 0)
            self.assertEqual(page["text"].encode(), raw.encode()[:page["next"]])
            if view == 'head':
                self.assertTrue(page['excerpt'])
                self.assertFalse(page['complete'])
                self.assertEqual(page['lineRanges'], [[1, 1]])
                self.assertEqual(page['evidenceRevision'], 'e' * 64)
        self.assertFalse(any(e["act"] == "context_summary_usage" for e in self.events))

    def test_mixed_batch_and_explicitly_required_read_stay_intact(self):
        messages = self.source()
        mixed = self.reads("mixed", 2, 150)
        mixed[-1].content = '{"ok":false,"error":"MIXED_BATCH_FAILURE"}'
        messages[2:2] = [*mixed, *self.reads("required", 1, 150)]
        messages[-1].content += " Keep the original read of required-0.py."
        with request_owner(self.session, "executor"), \
                patch.object(self.provider, "chat", return_value=Reply("expanded " * 30000)):
            prepared = context_manager.prepare(self.provider, self.provider._body(messages, []))
        context_manager.validate_pairs(prepared["messages"])
        ids = {row.get("tool_call_id") for row in prepared["messages"] if row["role"] == "tool"}
        self.assertTrue({"mixed-0", "mixed-1", "required-0"}.issubset(ids))
        self.assertFalse(any(ident.startswith("oldest-") for ident in ids))
        self.assertIn("MIXED_BATCH_FAILURE", json.dumps(prepared))


if __name__ == "__main__":
    unittest.main()
