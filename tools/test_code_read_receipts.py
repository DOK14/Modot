"""Code page receipts through the native Loop and serialized model requests."""
import json
import os
import sys
import unittest
import uuid
from unittest.mock import patch

from loop import agent_gateway, code_service, context_manager, context_view, delivery_review, evidence, projects, workbench as W
from loop.code_service import RuntimeView
from loop.context_inspection import request_owner
from loop.executor_core import ExecutorCore
from loop.loop import run
from loop.provider import Msg, OpenAICompatProvider, ProviderError
from loop.session import Session
from loop.tools import current_call, default_registry, reset_call, set_call
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


SOURCE = ("# Project source fixture\n" + "".join(
    f"def convert_{index}(number):\n    return number * {index} + {index + 1}\n\n"
    for index in range(80)
) + "def add(a, b):\n    return a + b\n")


class CodeReadReceiptTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.checkout = self.setup_code()
        self.file = self.checkout / "calc.py"
        self.file.write_bytes(SOURCE.encode("utf-8"))
        self.parent = self.t["id"]
        directory = self.root / "runs" / self.parent
        directory.mkdir(parents=True)
        (directory / "cwd.txt").write_text(str(self.execution_root), encoding="utf-8")
        self.sv._resolve_sid = RuntimeView()._resolve_sid
        self.session = Session(directory)
        self.session.task_input = dict(id="arithmetic", kind="new", revision=1)
        self.session.save(taskInput=self.session.task_input)
        self.provider = OpenAICompatProvider(
            base_url="http://127.0.0.1:1/v1", api_key="local-replay", model="deepseek-flash",
        )
        self.serial = 0
        self.provider.max_tokens = 32768
        self.provider.reasoning_effort = "low"
        context_manager.bind_capacity(self.session, self.provider, 131072)

    def replay(self, answer, *, resume_msgs=None, overflow_turn=None, should_stop=None,
               expected_status="success"):
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())["run_id"]
        self.session.context_scope = projects.scope(self.parent)["lastRun"]
        requests = []
        rejected = False
        self.summary_requests = []
        registry = default_registry(self.execution_root)
        core = ExecutorCore(self.session, self.execution_root)
        core.install(registry)

        def respond(request, should_stop=None):
            nonlocal rejected
            payload = json.loads(request.data)
            context_manager.validate_pairs(payload["messages"])
            if getattr(self.session, "context_summary_active", False):
                self.summary_requests.append(payload)
                message = dict(role="assistant", content="Read-only arithmetic source was inspected.")
                return dict(choices=[dict(message=message, finish_reason="stop")])
            if not rejected and len(requests) + 1 == overflow_turn:
                rejected = True
                self.rejected_request = payload
                error = ProviderError("fixture provider rejected the context", kind="bad_request", status=400)
                error.context_limit = dict(kind="api_context_limit", limit=131072, inputTokens=140000)
                raise error
            requests.append(payload)
            action = answer(len(requests), payload["messages"])
            if isinstance(action, tuple):
                name, args = action
                self.serial += 1
                message = dict(role="assistant", tool_calls=[dict(
                    id="fixture-" + str(self.serial), type="function",
                    function=dict(name=name, arguments=json.dumps(args)),
                )])
                return dict(choices=[dict(message=message, finish_reason="tool_calls")])
            return dict(choices=[dict(message=dict(role="assistant", content=action), finish_reason="stop")])

        def dispatch(operation, **args):
            return agent_gateway.dispatch(self.parent, dict(operation=operation, args=args,
                                          context=current_call()), server=self.sv)

        with patch.dict("os.environ", HARNESS_AGENT_URL="http://127.0.0.1/fixture"), \
                patch.object(agent_gateway, "_request", side_effect=dispatch), \
                patch.object(self.provider, "_once", side_effect=respond), request_owner(self.session, "executor"):
            result = run("Inspect the arithmetic implementation.", self.provider, registry, lambda: dict(ok=True),
                         session=self.session, executor_only=True, execution_core=core, max_turns=12,
                         max_same=10, parallel_tools=False, resume_msgs=resume_msgs,
                         should_stop=should_stop)
        self.assertEqual(result["status"], expected_status, result)
        return requests

    def page(self, tool="inspect_code", **args):
        path = "path" if tool == "read_project_resource" else "relative_path"
        return tool, {path: "calc.py", "resource_id": self.r["id"], **args}

    @staticmethod
    def receipts(request):
        return [json.loads(m["content"]) for m in request["messages"] if m["role"] == "tool"]

    def auto_selected_read(self):
        args = dict(relative_path='calc.py', line=1, line_count=3)
        packets = self.replay(lambda n, _: ('inspect_code', args) if n == 1 else 'Done.')
        ref = self.receipts(packets[-1])[0]['_harnessEvidence']
        token = set_call(dict(sessionId=self.parent, runId='next', actionId='reader', role='executor'))
        self.addCleanup(reset_call, token)
        return args, evidence.detail(self.parent, ref['actionId'], self.sv)

    def test_auto_selected_file_keeps_actual_source_without_changing_model_arguments(self):
        from loop.conversation_history import search

        args, item = self.auto_selected_read()
        aid, run_id = item['id'], item['runId']
        self.assertEqual(item['impact']['resourceId'], self.r['id'])
        self.assertNotIn('resource_id', item['input'])
        found = search(self.execution_root, kind='action', contains='calc.py')['items']
        self.assertEqual([(x['actionId'], x['access']) for x in found], [(aid, 'available')])
        page = evidence.tool_read(self.execution_root, aid, run_id, view='input')
        self.assertEqual(json.loads(page['text']), args)
        self.assertIn('Project source fixture', evidence.tool_read(self.execution_root, aid, run_id)['text'])

    def test_old_read_uses_only_original_tool_receipt_and_rechecks_permission(self):
        _, item = self.auto_selected_read()
        item['impact'].pop('resourceId', None)  # Record from before the directory was saved on the action.
        evidence.check_history_scope(self.parent, self.execution_root, item)
        for mismatch in (dict(id='f' * 32), dict(runId='other'),
                         dict(impact=dict(item['impact'], revision='different'))):
            with self.assertRaises(W.Problem) as unavailable:
                evidence.check_history_scope(self.parent, self.execution_root, dict(item, **mismatch))
            self.assertEqual(unavailable.exception.code, 'scope_unknown')
        self.assertEqual(self.grant(permission='none', write=False, execute=False, confirm=True)[0], 200)
        with self.assertRaises(W.Problem) as revoked:
            evidence.check_history_scope(self.parent, self.execution_root, item)
        self.assertEqual(revoked.exception.code, 'resource_denied')

    def test_definition_fallback_reuses_the_same_page_and_keeps_its_own_evidence(self):
        actions = [self.page("read_project_resource"), self.page(line=1, definition=True)]
        requests = self.replay(lambda turn, _: actions[turn - 1] if turn <= len(actions) else "Read verified.")
        full, fallback = self.receipts(requests[-1])
        self.assertEqual(full["text"], SOURCE)
        self.assertEqual(fallback["sameAs"], full["_harnessEvidence"])
        self.assertNotIn("text", fallback)
        self.assertEqual(fallback["definition"],
                         dict(available=False, complete=False, reason="no_enclosing_definition"))
        self.assertNotEqual(fallback["_harnessEvidence"], full["_harnessEvidence"])
        self.assertEqual(fallback["revision"], full["revision"])
        self.assertEqual(fallback["startLine"], 1)
        self.assertEqual(fallback["endLine"], full["endLine"])
        captured = [json.loads(m["content"]) for m in self.session.load()["msgs"] if m["role"] == "tool"]
        self.assertEqual([r["text"] for r in captured], [SOURCE, SOURCE])


    def test_identical_fragments_on_one_line_keep_distinct_offsets_and_file_versions(self):
        text = "源" * 6000 + "\n"
        self.file.write_bytes(text.encode("utf-8"))
        actions = [self.page(offset=0), self.page(offset=2000), self.page(offset=0), self.page(offset=0)]

        def answer(turn, _):
            if turn == 4:
                self.file.write_bytes((text + "# External edit beyond the page\n").encode("utf-8"))
            return actions[turn - 1] if turn <= len(actions) else "Read verified."

        reqs = self.replay(answer)
        first, other_offset, repeated, changed = self.receipts(reqs[-1])
        self.assertEqual([r["text"] for r in (first, other_offset, changed)], ["源" * 2000] * 3)
        self.assertEqual((first["startLine"], other_offset["startLine"]), (1, 1))
        self.assertEqual((first["nextOffset"], other_offset["nextOffset"]), (2000, 4000))
        self.assertEqual(repeated["sameAs"], first["_harnessEvidence"])
        self.assertEqual((repeated["startOffset"], repeated["endOffset"]), (0, 2000))
        self.assertTrue(repeated["truncated"] and repeated["hasMore"])
        self.assertNotEqual(first["revision"], changed["revision"])
        self.assertNotIn("sameAs", changed)


    def test_definition_result_and_fallback_are_preserved_independently_of_the_page(self):
        original = "# Module header\ndef convert(x):\n    return x + 1\n"
        self.file.write_bytes(original.encode("utf-8"))
        broken = original + "\ndef broken(:\n"
        actions = [self.page(line=2, line_count=2), self.page(line=2, definition=True),
                   self.page(line=1, line_count=1, definition=True), self.page(offset=0),
                   self.page(line=1, definition=True)]

        def answer(turn, _):
            if turn == 4:
                self.file.write_bytes(broken.encode("utf-8"))
            return actions[turn - 1] if turn <= len(actions) else "Read verified."

        requests = self.replay(answer)
        original_range, defined, missed, invalid_source, unparseable = self.receipts(requests[-1])
        self.assertEqual(defined["definition"], dict(available=True, complete=True, name="convert",
                         kind="FunctionDef", startLine=2, endLine=3))
        # The precise page and definition facts survive even when a tiny page
        # costs less to send verbatim than an action reference.
        self.assertEqual(defined.get("text", original_range["text"]), "def convert(x):\n    return x + 1\n")
        self.assertEqual(missed["text"], "# Module header\n")
        self.assertEqual(missed["definition"]["reason"], "no_enclosing_definition")
        self.assertEqual(invalid_source["text"], broken)
        self.assertEqual(unparseable["definition"]["reason"], "unparseable_source")
        self.assertEqual(unparseable.get("text", invalid_source["text"]), broken)

    def test_same_name_and_bytes_in_another_code_resource_have_separate_anchors(self):
        other = self.root / "second-code-root"
        other.mkdir()
        (other / self.file.name).write_bytes(self.file.read_bytes())
        url = "/api/v2/projects/" + self.p["id"] + "/resources"
        status, resource = W.handle("POST", url, {}, dict(path=str(other), kind="code"), self.sv)
        self.assertEqual(status, 200, resource)
        W.handle("POST", url + "/" + resource["id"] + "/permission", {},
                 dict(permission="read", write=False, execute=False, confirm=True), self.sv)
        projects.set_scope(self.parent, dict(projectId=self.p["id"],
                           resourceIds=[self.r["id"], resource["id"]]), self.sv)
        projects.snapshot(self.parent)
        actions = [self.page(), self.page(resource_id=resource["id"]), self.page()]
        requests = self.replay(lambda turn, _: actions[turn - 1] if turn <= len(actions) else "Read verified.")
        first, same_name, repeat = self.receipts(requests[-1])
        self.assertEqual(same_name["text"], first["text"])
        self.assertEqual(same_name["revision"], first["revision"])
        self.assertEqual(repeat["sameAs"], first["_harnessEvidence"])
        self.assertNotEqual(repeat["sameAs"], same_name["_harnessEvidence"])

    def test_checkpoint_removal_rebuilds_anchors_from_retained_tool_groups(self):
        def retire(all_pages):
            source = self.session._context_view_source
            positions = [i + 1 for i, m in enumerate(source["messages"]) if m["role"] == "tool"]
            cutoff = positions[-1] if all_pages else positions[0]
            W.atomic_json(context_view.summary_path(self.session), dict(
                sourceCount=cutoff, sourceVersion=context_view.prefix_version(source, cutoff),
                scope=context_view.scope_key(self.session), text="The project is still being read.", toolResults={},
            ))

        def answer(turn, _):
            if turn in (3, 4):
                retire(all_pages=turn == 4)
            return self.page() if turn < 5 else "Read verified."

        requests = self.replay(answer)
        first, duplicate = self.receipts(requests[2])
        self.assertEqual(duplicate["sameAs"], first["_harnessEvidence"])
        rebuilt, next_duplicate = self.receipts(requests[3])
        self.assertEqual(rebuilt["_harnessEvidence"], duplicate["_harnessEvidence"])
        self.assertEqual(rebuilt["text"], SOURCE)
        self.assertEqual(next_duplicate["sameAs"], rebuilt["_harnessEvidence"])
        current, = self.receipts(requests[4])
        self.assertEqual(current["text"], SOURCE)
        self.assertNotIn("sameAs", current)
        # The canonical raw action remains available under its original identity.
        ref = first["_harnessEvidence"]
        first_page = evidence.output(self.parent, ref["actionId"], 0, self.sv)
        self.assertTrue(first_page["hasMore"])
        next_page = evidence.output(self.parent, ref["actionId"], first_page["next"], self.sv)
        original = json.loads(first_page["text"] + next_page["text"])
        self.assertEqual(original["text"], SOURCE)
        self.assertNotIn("_harnessCodePage", original)

    def test_revocation_removes_retained_code_and_does_not_turn_a_denied_read_into_success(self):
        def answer(turn, _):
            if turn == 3:
                code, result = self.grant(permission="none", write=False, execute=False, confirm=True)
                self.assertEqual(code, 200, result)
            return self.page() if turn < 4 else "Read status verified."

        requests = self.replay(answer)
        first, short = self.receipts(requests[2])
        self.assertEqual(short["sameAs"], first["_harnessEvidence"])
        first_after_revoke, second_after_revoke, denied = self.receipts(requests[-1])
        self.assertEqual([r["codePageView"] for r in (first_after_revoke, second_after_revoke)],
                         ["scope_changed", "scope_changed"])
        self.assertEqual(denied["code"], "resource_denied")
        self.assertFalse(denied["ok"])
        self.assertNotIn("convert_79", json.dumps(requests[-1]))
        self.assertNotIn("sameAs", json.dumps(requests[-1]))
        with self.assertRaises(W.Problem) as refused:
            evidence.output(self.parent, first["_harnessEvidence"]["actionId"], 0, self.sv)
        self.assertEqual(refused.exception.code, "resource_denied")


    def test_overflow_retry_keeps_a_complete_page_and_the_original_field_is_retrievable(self):
        found = []
        query = {}

        def answer(turn, messages):
            if turn < 3:
                return self.page()
            if turn == 3:
                return "use_tool_group", dict(group="history")
            if turn == 4:
                checkpoints = context_manager.checkpoint_page(self.session.dir)
                checkpoint, = checkpoints["checkpoints"]
                key = checkpoint["id"]
                archive = W.read(self.session.dir / "context-checkpoints" / ("cp-" + key + ".json"))
                position = next(i for i, message in enumerate(archive["original"]["messages"])
                                if message.get("tool_call_id") == "fixture-1")
                query.update(checkpoint_id=key, message_index=position, content_field="text")
                return "read_context_history", query
            page = self.receipts({"messages": messages})[-1]
            self.assertTrue(page["ok"], page)
            found.append(page["text"])
            if page["hasMore"]:
                query.update(offset=page["nextOffset"], message_version=page["messageVersion"])
                return "read_context_history", query
            return "Read and recovered."

        requests = self.replay(answer, overflow_turn=3)
        first, short = self.receipts(self.rejected_request)
        self.assertEqual(short["sameAs"], first["_harnessEvidence"])
        restored, = self.receipts(requests[2])
        self.assertEqual(restored["text"], SOURCE)
        self.assertEqual(restored["_harnessEvidence"], short["_harnessEvidence"])
        self.assertEqual(json.loads("".join(found)), SOURCE)
        self.assertEqual(len(self.summary_requests), 1)

    def test_a_resumed_run_gets_its_own_complete_page(self):
        first = self.replay(lambda turn, _: self.page() if turn == 1 else "Read verified.")
        previous, = self.receipts(first[-1])
        saved = self.session.load()
        runtime_path = self.session.dir / "runtime.json"
        W.atomic_json(runtime_path, dict(W.read(runtime_path), pid=0, state="completed"))
        self.session = Session(self.session.dir)
        self.session.task_input = dict(saved["taskInput"], kind="resume", previousRunId=saved["run_id"])
        messages = [Msg.load(m) for m in saved["msgs"]]
        next_run = self.replay(lambda turn, _: self.page() if turn < 3 else "Read verified.",
                               resume_msgs=messages)
        old, current, again = self.receipts(next_run[-1])
        self.assertEqual(old["_harnessEvidence"], previous["_harnessEvidence"])
        self.assertNotEqual(current["_harnessEvidence"]["runId"], old["_harnessEvidence"]["runId"])
        self.assertEqual(current["text"], SOURCE)
        self.assertEqual(again["sameAs"], current["_harnessEvidence"])


    def acceptance_trial(self, *, revise_after_check=False, stop_after_check=False,
                         edit_checkout_after_check=False):
        from loop import permissions

        permissions.change_preset(
            dict(sandboxDraft=True, expectedRevision=permissions.profile(self.parent)["revision"]),
            self.parent,
        )
        W.safe_git(self.ws, ["switch", "-c", "agent/code-page-verification"])
        notes = self.checkout / "notes.txt"
        if edit_checkout_after_check:
            notes.write_bytes(b"Original notes.\n")
            W.safe_git(self.ws, ["add", "notes.txt"])
            W.safe_git(self.ws, ["commit", "-m", "Add fixture notes"])
        target = dict(kind="code", id=self.r["id"])
        url = "/" + self.parent + "/delivery"
        argv = [sys.executable, "-B", "check.py"]
        broken = SOURCE.replace("return a + b", "return a - b")
        fixed = SOURCE.replace("return a + b", "return a + b + 0")
        revised = SOURCE.replace("return a + b", "return a + b + 1")
        evidence_rows = []
        gates = []
        stage_revision = staged_file_revision = None
        stage_action = stage_check_target = None
        stopped = False

        def command(operation, *, expected_status=200, **fields):
            saved = delivery_review.load(delivery_review.storage(self.parent)[0])
            code, result = self.call("POST", url, dict(id=uuid.uuid4().hex, operation=operation,
                                     expectedRevision=saved["revision"], **fields))
            self.assertEqual(code, expected_status, result)
            return result

        required = command("requirement", text="The existing arithmetic assertion passes",
                           required=True, target=target)["record"]["id"]

        def check(revision=None):
            revision = revision or delivery_review.current_target(self.parent, target)["revision"]
            return "run_project_check", dict(resource_id=self.r["id"], argv=argv,
                expected_revision=revision, purpose="acceptance", yield_time_ms=30000)

        def gate(expected):
            observed = delivery_review.executor_gate(self.session.dir, self.session.task_input)["ok"]
            self.assertEqual(observed, expected)
            gates.append(observed)

        def coverage(action_id, selected, *, error=None):
            result = command("coverage", expected_status=409 if error else 200,
                             requirementId=required, kind="automatic", target=selected,
                             actionId=action_id, note="The original assertion was actually executed")
            if error:
                self.assertEqual(result["code"], error, result)
            return result

        def observed_check(messages, expected, revision):
            last_receipt = self.receipts({"messages": messages})[-1]
            action_id = last_receipt["_harnessEvidence"]["actionId"]
            latest = [op for op in code_service.operations(self.parent)["operations"] if op["operation"] == "check"][-1]
            self.assertEqual(latest["source"]["actionId"], action_id)
            self.assertEqual(latest["beforeRevision"], revision)
            raw = latest["result"]
            self.assertEqual(raw["verification"]["status"], expected)
            self.assertIsNotNone(latest.get("processId"))
            evidence_rows.append(dict(check=latest["target"]["argv"], purpose=latest.get("purpose") or "acceptance",
                                      revision=revision, processId=latest["processId"], state=expected))
            return action_id

        def record(messages, expected):
            current = delivery_review.current_target(self.parent, target)
            coverage(observed_check(messages, expected, current["revision"]), current)
            gate(expected == "passed")

        def answer(turn, messages):
            nonlocal stage_revision, staged_file_revision, stage_action, stage_check_target, stopped
            if turn == 1:
                return self.page("read_project_resource")
            if turn == 2:
                return self.page(line=1, definition=True)
            if turn in (3, 5):
                return check()
            if turn == 4:
                record(messages, "passed")
                self.file.write_bytes(broken.encode("utf-8"))
                gate(False)
                return self.page()
            if turn == 6:
                read_before, _ = self.receipts({"messages": messages})[-2:]
                self.assertIn("return a - b", read_before["text"])
                record(messages, "failed")
                return "edit_project_file", dict(resource_id=self.r["id"], relative_path="calc.py",
                    expected_revision=read_before["revision"], old_text="    return a - b",
                    new_text="    return a + b + 0")
            if turn == 7:
                edit = self.receipts({"messages": messages})[-1]
                self.assertTrue(edit["ok"], edit)
                stage_revision = edit["projectRevision"]
                self.assertTrue(stage_revision.startswith("stage:"), edit)
                gate(False)
                return self.page()
            if turn == 8:
                staged_file_revision = self.receipts({"messages": messages})[-1]["revision"]
                return check(stage_revision)
            if turn == 9:
                stage_action = observed_check(messages, "passed", stage_revision)
                stage_check_target = delivery_review.current_target(self.parent, target)
                self.assertEqual(self.file.read_bytes(), broken.encode("utf-8"))
                coverage(stage_action, stage_check_target, error="check_unverified")
                coverage(stage_action, dict(stage_check_target, revision=stage_revision), error="target_changed")
                if revise_after_check:
                    return "edit_project_file", dict(resource_id=self.r["id"], relative_path="calc.py",
                        expected_revision=staged_file_revision, old_text="    return a + b + 0",
                        new_text="    return a + b + 1")
                if edit_checkout_after_check:
                    notes.write_bytes(b"Notes changed outside the staged draft after the check.\n")
                    self.assertNotEqual(delivery_review.current_target(self.parent, target), stage_check_target)
                stopped = stop_after_check
            return "Checked the staged arithmetic implementation."

        requests = self.replay(answer, should_stop=lambda: stopped,
                               expected_status="paused" if stop_after_check else "success")
        current = delivery_review.current_target(self.parent, target)
        writeback, = [row for event in self.session.events() if event["act"] == "project_writeback"
                      for row in event["results"] if row["resourceId"] == self.r["id"]]
        if stop_after_check:
            self.assertEqual(writeback["state"], "retained", writeback)
            self.assertEqual(writeback["revision"], stage_revision)
            self.assertEqual(current, stage_check_target)
            self.assertEqual(self.file.read_bytes(), broken.encode("utf-8"))
            coverage(stage_action, current, error="check_unverified")
        else:
            self.assertEqual(writeback["state"], "published", writeback)
            self.assertNotEqual(current, stage_check_target)
            expected = revised if revise_after_check else fixed
            self.assertEqual(self.file.read_bytes(), expected.encode("utf-8"))
            if revise_after_check:
                self.assertNotEqual(writeback["revision"], stage_revision)
                coverage(stage_action, current, error="check_unverified")
            else:
                self.assertEqual(writeback["revision"], stage_revision)
                if edit_checkout_after_check:
                    self.assertEqual(writeback["paths"], ["calc.py"], writeback)
                    self.assertEqual(notes.read_bytes(), b"Notes changed outside the staged draft after the check.\n",
                                     writeback)
                    coverage(stage_action, current, error="check_unverified")
                else:
                    coverage(stage_action, current)
                    fact = evidence.detail(self.parent, stage_action, self.sv)
                    task = self.session.task_input
                    self.assertTrue(delivery_review.historical_check(self.parent, fact, current, task))
                    self.assertFalse(delivery_review.historical_check(
                        self.parent, fact, current, dict(task, revision=task["revision"] + 1)))
        final_gate = not (revise_after_check or stop_after_check or edit_checkout_after_check)
        gate(final_gate)
        operation_rows = [op for op in code_service.operations(self.parent)["operations"] if op["operation"] == "check"]
        self.assertEqual(len(operation_rows), 3)
        self.assertEqual(len({row["processId"] for row in evidence_rows}), 3)
        self.assertEqual(len({row["revision"] for row in evidence_rows}), 3)
        self.assertEqual(gates, [True, False, False, False, final_gate])
        return dict(gates=gates, evidence=evidence_rows, modelRequests=len(requests))

    def test_code_reads_preserve_the_real_check_and_current_candidate_coverage(self):
        self.acceptance_trial()

    def test_staged_check_cannot_cover_a_later_edit_that_was_written_back(self):
        self.acceptance_trial(revise_after_check=True)

    def test_staged_check_cannot_cover_an_unpublished_draft(self):
        self.acceptance_trial(stop_after_check=True)

    def test_staged_check_cannot_cover_external_checkout_edits_before_writeback(self):
        self.acceptance_trial(edit_checkout_after_check=True)

if __name__ == "__main__":
    unittest.main()
