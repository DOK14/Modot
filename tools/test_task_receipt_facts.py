"""Task handoff reads the original observations through normal receipt permissions."""

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from loop import context_manager, context_view, evidence, permissions, workbench as W
from loop.context_manager import fingerprint
from loop.session import Session
from loop.task_receipt_facts import iter_read_facts
from loop.tools import current_call
from tools import test_code_read_receipts as fixtures


class TaskReceiptFactsTests(unittest.TestCase):
    def setUp(self):
        # Share a real project, provider replay and tools without rediscovering
        # the whole suite as inherited tests in offline acceptance.
        self.case = fixtures.CodeReadReceiptTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def facts(self, *runs):
        case = self.case
        return list(iter_read_facts(case.session, case.execution_root, runs or [case.session.run_id]))

    def test_reopen_after_a_completed_write_recovers_once_without_executing(self):
        case = self.case
        permissions.change_preset(dict(mode="full", expectedRevision=1, confirm=True), case.parent)
        path = case.checkout / "saved.txt"
        case.replay(lambda n, _: ("write_project_file", dict(resource_id=case.r["id"],
                    relative_path=path.name, text="once", create=True)) if n == 1 else "done")
        self.assertEqual(path.read_text(), "once")
        modified = path.stat().st_mtime_ns
        saved = case.session.load()
        messages = saved["msgs"]
        tool_index = next(i for i, row in enumerate(messages) if row["role"] == "tool")
        call_id = messages[tool_index]["tool_call_id"]
        # 模拟进程只来得及保存工具事件，上一次消息检查点还没有这对调用和回执。
        case.session.save(status="running", turns=1, writeRunOffset=None, msgs=messages[:tool_index - 1])
        for _ in range(2):
            restored = Session(case.session.dir).load_for_resume()
            receipt, = [row for row in restored["msgs"] if row.get("tool_call_id") == call_id]
            completed, = restored["interruptedWrites"]
            self.assertEqual(json.loads(receipt["content"])["operationId"], completed["operationId"])
            self.assertEqual(completed["path"], path.name)
            self.assertEqual(path.stat().st_mtime_ns, modified)
        # 另一种中断点是请求已保存，但还没来得及把执行结果追加到同一组。
        case.session.save(status="error", turns=1, writeRunOffset=0, msgs=messages[:tool_index])
        restored = Session(case.session.dir).load_for_resume()["msgs"]
        self.assertEqual(len(restored), tool_index + 1)
        self.assertEqual(restored[tool_index - 1], messages[tool_index - 1])
        self.assertEqual(restored[tool_index]["tool_call_id"], call_id)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        self.assertEqual(sum(e.get("act") == "tool" for e in case.session.events()), 1)

    def test_memory_failure_after_a_write_preserves_progress_without_atlas_reload(self):
        case = self.case
        permissions.change_preset(dict(mode="full", expectedRevision=1, confirm=True), case.parent)
        path = case.checkout / "done.txt"
        with patch("loop.executor_core.ExecutorCore.observe", side_effect=MemoryError()), \
                patch("loop.atlas_annotations.settle_run_turns") as settle:
            case.replay(lambda *_: ("write_project_file", dict(resource_id=case.r["id"],
                        relative_path=path.name, text="done", create=True)), expected_status="error")
        settle.assert_not_called()
        self.assertEqual(path.read_text(), "done")
        reopened = Session(case.session.dir).load_for_resume()
        self.assertEqual(reopened["status"], "error")
        self.assertEqual(len(reopened["interruptedWrites"]), 1)
        self.assertEqual(sum(m["role"] == "tool" for m in reopened["msgs"]), 1)

    def test_unreadable_checkpoint_cannot_be_overwritten_by_partial_metadata(self):
        session = self.case.session
        before = session.state_path.read_bytes()
        with patch.object(session, "load", side_effect=MemoryError()), self.assertRaises(MemoryError):
            session.save(status="error")
        self.assertEqual(session.state_path.read_bytes(), before)

    def test_historical_page_keeps_original_lines_version_and_sequence(self):
        case = self.case
        requests = case.replay(lambda n, _: case.page(line=2, line_count=2) if n == 1 else 'Done.')
        receipt, = case.receipts(requests[-1])
        ref = receipt['_harnessEvidence']
        item = evidence.detail(case.parent, ref['actionId'], case.sv)
        events = (case.session.dir / 'events.jsonl').read_text(encoding='utf8').splitlines()
        event = next(e for e in map(json.loads, events) if e['act'] == 'tool')
        case.file.write_text('new content', encoding='utf8')
        fact, = self.facts()
        self.assertIsNone(current_call())
        self.assertEqual(fact, dict(**ref, tool='inspect_code', resourceId=case.r['id'], seq=event['seq'], completed=True,
                                   path='calc.py', revision=receipt['revision'], startLine=2, endLine=3,
                                   hasMore=True, evidenceRevision=item['evidenceRevision'],
                                   firstLine='def convert_0(number):', lastLine='    return number * 0 + 1',
                                   pageDelivery='confirmed'))
        self.assertEqual(self.facts('other-run'), [])

    def test_same_page_pointer_is_not_a_second_full_delivery(self):
        case = self.case
        case.replay(lambda n, _: case.page() if n <= 2 else 'Done.')
        latest, first = self.facts()
        self.assertGreater(latest['seq'], first['seq'])
        self.assertEqual(latest['revision'], first['revision'])
        self.assertEqual(first['pageDelivery'], 'confirmed')
        self.assertEqual(latest['pageDelivery'], 'unconfirmed')

    def test_unconfirmed_request_still_has_a_tool_result(self):
        case = self.case
        case.replay(lambda n, _: case.page('read_project_resource') if n == 1 else 'Done.')
        fact, = self.facts()
        self.assertEqual(fact['pageDelivery'], 'confirmed')
        for saved in (case.session.dir / 'model-responses').glob('*.json'):
            saved.unlink()
        self.assertEqual(self.facts(), [dict(fact, pageDelivery='unconfirmed')])

    def replay_segments(self, *, gap=0, same_file_other_action=False, shorten=False):
        case = self.case
        case.file.write_bytes(('标题\n' + fixtures.SOURCE).encode('utf8'))
        case.replay(lambda n, _: case.page() if n <= 2 else 'Done.')
        fact, previous = self.facts()
        self.assertEqual(fact['pageDelivery'], 'unconfirmed')

        runtime = case.session.dir / 'runtime.json'
        W.atomic_json(runtime, dict(W.read(runtime), pid=0, state='completed'))
        case.session = Session(case.session.dir)
        case.session.task_input = dict(case.session.load()['taskInput'], kind='resume', previousRunId=fact['runId'])
        pages = []

        def lookup(n, messages):
            if n == 1:
                return 'use_tool_group', dict(group='history')
            target = previous if same_file_other_action else fact
            args = dict(action_id=target['actionId'], run_id=target['runId'])
            if n > 2:
                last = case.receipts(dict(messages=messages))[-1]
                pages.append(last)
                if not last['hasMore']:
                    return 'Done.'
                start = last['next'] + (gap if n == 3 else 0)
                args.update(view='raw', after=start, evidence_revision=last['evidenceRevision'])
            return 'read_action_evidence', args

        prepare = context_manager.prepare
        checkpoint = 'd' * 32

        def under_pressure(*args, **kwargs):
            original = prepare(*args, **kwargs)
            if not shorten:
                return original
            candidate = deepcopy(original)
            for msg in candidate['messages']:
                if msg.get('role') != 'tool':
                    continue
                receipt = json.loads(msg['content'])
                if not receipt.get('historicalEvidence'):
                    continue
                # First send a smaller real prefix. Later requests retain the
                # cursor with an empty reminder, as in the 128K run.
                msg['content'] = context_view._resume_page(receipt, 'formatted', head_size=420)
                if pages:
                    msg['content'] = context_view._resume_page(receipt, 'formatted', delivered=True)
                else:
                    row = dict(id=checkpoint, role='executor', runId=case.session.run_id,
                               original=original, sourceVersion=fingerprint(original),
                               candidate=candidate, candidateVersion=fingerprint(candidate))
                    row['recordVersion'] = fingerprint(row)
                    target = case.session.dir / 'context-checkpoints'
                    target.mkdir(exist_ok=True)
                    W.atomic_json(target / f'cp-{checkpoint}.json', row)
                    case.session.context_checkpoint_refs = {'executor:' + row['candidateVersion']: checkpoint}
                break
            return candidate

        with patch.object(evidence, 'DEFAULT_PAGE_BYTES', 1200), \
                patch.object(context_manager, 'prepare', under_pressure):
            case.replay(lookup)
        self.assertGreater(len(pages), 2)
        self.assertNotEqual(len(pages[0]['text']), pages[0]['next'])
        return fact, pages

    def test_replayed_segments_must_belong_to_the_task_and_reach_the_model(self):
        fact, pages = self.replay_segments()
        case = self.case
        selected = fact['runId'], case.session.run_id
        self.assertEqual(self.facts(fact['runId'])[0]['pageDelivery'], 'unconfirmed')
        self.assertEqual(self.facts(*selected)[0], dict(fact, pageDelivery='confirmed'))
        last_id = pages[-1]['_harnessEvidence']['actionId']
        for request in (case.session.dir / 'context-requests').glob(selected[1] + '-*.json'):
            snapshot = json.loads(request.read_text(encoding='utf8'))
            if any(item.get('actionId') == last_id for item in snapshot['results']):
                (case.session.dir / 'model-responses' / request.name).unlink()
        self.assertEqual(self.facts(*selected)[0]['pageDelivery'], 'unconfirmed')

    def test_missing_even_one_byte_leaves_the_page_unconfirmed(self):
        fact, pages = self.replay_segments(gap=1)
        self.assertEqual(sum(len(p['text'].encode('utf8')) for p in pages), pages[-1]['bytes'] - 1)
        self.assertEqual(self.facts(fact['runId'], self.case.session.run_id)[0]['pageDelivery'], 'unconfirmed')

    def test_shortened_raw_page_uses_only_the_checkpoint_prefix_received(self):
        fact, pages = self.replay_segments(shorten=True)
        self.assertEqual(len(pages[0]['text']), 420)
        selected = fact['runId'], self.case.session.run_id
        self.assertEqual(self.facts(*selected)[0]['pageDelivery'], 'confirmed')
        # A reminder with a cursor is not evidence of the first prefix.
        request, = [path for path in (self.case.session.dir / 'context-requests').glob(selected[1] + '-*.json')
                    if W.read(path).get('checkpointId')]
        snapshot = W.read(request)
        evidence_id = pages[0]['_harnessEvidence']['actionId']
        result = next(row for row in snapshot['results'] if row.get('actionId') == evidence_id)
        for change in (dict(callId='different-action'), dict(version='different-version')):
            W.atomic_json(request, dict(snapshot, results=[dict(result, **change)]))
            self.assertEqual(self.facts(*selected)[0]['pageDelivery'], 'unconfirmed')
        W.atomic_json(request, snapshot)
        (self.case.session.dir / 'model-responses' / request.name).unlink()
        self.assertEqual(self.facts(*selected)[0]['pageDelivery'], 'unconfirmed')

    def test_next_segment_after_actual_cursor_must_not_count_an_unsent_byte(self):
        fact, pages = self.replay_segments(shorten=True, gap=1)
        self.assertLess(pages[0]['next'], 1200)
        self.assertEqual(self.facts(fact['runId'], self.case.session.run_id)[0]['pageDelivery'], 'unconfirmed')

    def test_retrieving_same_file_for_another_action_does_not_cover_this_one(self):
        fact, pages = self.replay_segments(same_file_other_action=True)
        self.assertNotEqual(pages[0]['evidenceRevision'], fact['evidenceRevision'])
        self.assertEqual(self.facts(fact['runId'], self.case.session.run_id)[0], fact)

    def test_revoking_auto_selected_directory_hides_its_history(self):
        case = self.case
        case.replay(lambda n, _: ('inspect_code', dict(relative_path='calc.py', line=n)) if n <= 2 else 'Done.')
        facts = iter_read_facts(case.session, case.execution_root, [case.session.run_id])
        self.assertEqual(next(facts)['resourceId'], case.r['id'])
        self.assertIsNone(current_call())
        self.assertEqual(case.grant(permission='none', write=False, execute=False, confirm=True)[0], 200)
        self.assertEqual(list(facts), [])
        self.assertEqual(self.facts(), [])

    def test_old_run_uses_original_saved_directory_binding(self):
        case = self.case
        case.replay(lambda n, _: ('inspect_code', dict(relative_path='calc.py')) if n == 1 else 'Done.')
        # Old logs recorded automatic directory selection only in the saved code page.
        log = case.session.dir / 'events.jsonl'
        rows = [json.loads(line) for line in log.read_text(encoding='utf8').splitlines()]
        for row in rows:
            if row.get('tool') == 'inspect_code':
                row.get('impact', {}).pop('resourceId', None)
        log.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf8')
        old_run = case.session.run_id
        with patch.object(case.session, 'run_id', 'next'):
            fact, = self.facts(old_run)
            self.assertEqual((fact['runId'], fact['resourceId']), (old_run, case.r['id']))
            self.assertEqual(list(iter_read_facts(case.session, case.checkout, [old_run])), [])

    def test_resource_listing_and_missing_original_are_not_source_pages(self):
        case = self.case
        actions = [case.page('read_project_resource', path='.'), case.page('read_project_resource')]
        case.replay(lambda n, _: actions[n-1] if n <= len(actions) else 'Done.')
        fact, = self.facts()
        self.assertEqual((fact['resourceId'], fact['path']), (case.r['id'], 'calc.py'))
        (case.session.dir / 'evidence-output' / (fact['actionId'] + '.json')).unlink()
        self.assertEqual(self.facts(), [])


if __name__ == '__main__':
    unittest.main()
