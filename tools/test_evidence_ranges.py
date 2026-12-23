"""Targeted historical reads through the normal tool, original log and checkpoint."""

import json
from pathlib import Path
import unittest

from loop import context_archive, evidence, history_compaction, projects, tool_results, tool_spill
from loop import workbench as W
from loop.loop import _tool_result_message
from loop.session import Session
from loop.tools import current_call, default_registry, reset_call, set_call
from loop.work_folders import conversation_resource
from tools import test_history_retrieval as history
from tools.test_conversations import ConversationFixture


class EvidenceRangeTests(ConversationFixture, unittest.TestCase):
    fixture = history.HistoryTests.fixture

    def source(self, _):
        return history.HistoryTests.source(self, self.payload)

    def prepare(self, text, *, start=1, more=False, code=True):
        self.payload = dict(ok=True, text=text, path='正文.py', revision='file-77',
                            startLine=start, hasMore=more)
        self.resource = conversation_resource()
        self.event = dict(tool='inspect_code', args=dict(resource_id=self.resource['id'], path='正文.py'))
        self.thread, self.aid, self.repo = self.fixture(**(self.event if code else {}))
        self.ident = self.thread['id']
        self.dir = self.root / self.ident
        self.file = self.dir / 'evidence-output' / (self.aid + '.json')
        W.change_registry(lambda data: data['threads'][self.ident].update(
            workResource=self.resource, resourceIds=[self.resource['id']]))
        projects.snapshot(self.ident)
        self.registry = default_registry(Path(self.repo))
        tool_results.install_native_contracts(self.registry)
        self.reader = self.registry.get('read_action_evidence')
        self.ref = dict(action_id=self.aid, run_id='run')

    def append(self, seq, text):
        aid = f'{seq:032x}'
        run = 'other'
        meta = evidence.capture(Session(self.dir), aid, dict(self.payload, text=text, path=f'{seq}.py'))
        with (self.dir / 'events.jsonl').open('a', encoding='utf8') as stream:
            stream.write(json.dumps(dict(seq=seq, act='action', role='executor', state='completed',
                                         run_id=run, action_id=aid, outputEvidence=meta, **self.event)) + '\n')
        path = self.dir / 'context-requests' / 'other-action.json'
        path.write_text(json.dumps(dict(runId=run, role='executor', resourceScope=dict(
            resources=[dict(id=self.resource['id'])]))), encoding='utf8')
        return dict(action_id=aid, run_id=run)

    def model_page(self, args, share):
        owner = dict(current_call(), actionId='b' * 32, toolCallId='query', evidenceInputTokens=share)
        token = set_call(owner)
        try:
            receipt = self.reader(args)
        finally:
            reset_call(token)
        job = dict(name=self.reader.name, tool=self.reader, args=args, action_id=owner['actionId'], cid='query')
        message, _ = _tool_result_message(job, receipt, session=None, turn=1, run_id=owner['runId'],
                                          native=True, registry=self.registry, record=lambda *a, **kw: None)
        self.assertLessEqual(history_compaction._cold_token_bound([message.to_dict()], []), share)
        self.assertLessEqual(len(message.content.encode()), tool_spill.PAGE_BYTES)
        page = json.loads(message.content)
        self.assertNotIn('spill', page)
        self.assertEqual(page['items'], receipt['items'])
        return page

    def test_actual_code_lines_and_bookends_retain_source_and_original(self):
        self.prepare('标题\n    print("甲")\n    # 中段\n末尾\n', start=51, more=True)
        before = self.file.read_bytes()
        read = lambda view, **params: self.reader(dict(self.ref, view=view, **params))
        page = read('bookends')
        self.assertEqual(page['text'], '标题\n末尾')
        self.assertEqual(page['lineRanges'], [[51, 51], [54, 54]])
        self.assertEqual((page['source']['actionId'], page['source']['runId']), (self.aid, 'run'))
        self.assertEqual((page['revision'], page['path']), ('file-77', '正文.py'))
        self.assertTrue(page['excerpt'] and page['sourceHasMore'])
        self.assertFalse(page['hasMore'])
        self.assertEqual(read('head', line_count=2)['text'], '标题\n    print("甲")')
        self.assertEqual(read('tail', line_count=2)['text'], '    # 中段\n末尾')
        self.assertEqual(read('lines', line=52, line_count=2)['text'], '    print("甲")\n    # 中段')
        self.assertEqual(read('bookends', line_count=3)['text'], self.payload['text'].rstrip('\n'))
        self.assertEqual(self.file.read_bytes(), before)
        self.assertEqual(self.reader(self.ref)['text'].encode(), before)

    def test_search_uses_original_lines_not_serialized_metadata(self):
        self.prepare('def a():\n    return 3\n\ndef b():\n    return 4', start=15)
        args = dict(self.ref, view='search', contains='return')
        self.assertEqual(self.reader(args)['text'], '16:     return 3\n19:     return 4')
        self.assertEqual(self.reader(dict(args, line_count=1))['matchedLines'], 1)
        miss = self.reader(dict(args, contains='正文.py'))
        self.assertEqual((miss['matchedLines'], miss['text']), (0, ''))
        with self.assertRaises(W.Problem) as error:
            self.reader(dict(self.ref, view='lines', line=1))
        self.assertEqual(error.exception.code, 'invalid_line')

    def test_selection_cursor_is_bound_to_action_and_respects_utf8(self):
        line = '  "' + 'a😀界\\' * 1300 + '"'
        self.prepare('头\n' + line)
        args = dict(self.ref, view='tail')
        first = self.reader(args)
        self.assertTrue(first['hasMore'])
        self.assertTrue(first['excerpt'])
        self.assertEqual(first['next'], len(first['text'].encode()))
        args.update(after=first['next'])
        for stale in (None, 'wrong'):
            with self.assertRaises(W.Problem) as error:
                self.reader(dict(args, evidence_revision=stale))
            self.assertEqual(error.exception.code, 'evidence_changed')
        total = first['text']
        while len(total) < len(line):
            page = self.reader(dict(args, after=len(total.encode()), evidence_revision=first['evidenceRevision']))
            self.assertTrue(page['text'])
            total += page['text']
        self.assertEqual(total, line)
        self.assertFalse(page['hasMore'])

    def test_missing_original_never_turns_a_summary_into_source_lines(self):
        self.prepare('正文不可见')
        events = self.dir / 'events.jsonl'
        row = json.loads(events.read_text(encoding='utf8'))
        row.update(outputEvidence=dict(state='missing'), summary='仅供展示的摘要')
        events.write_text(json.dumps(row) + '\n', encoding='utf8')
        page = self.reader(dict(items=[self.ref], view='tail'))
        self.assertEqual(page['items'][0]['code'], 'evidence_missing')
        self.assertNotIn('text', page['items'][0])
        self.assertFalse(self.reader(self.ref)['complete'])

    def test_twelve_receipts_fit_in_a_single_model_message_and_keep_run_ids(self):
        body = '开头\n' + '内容\n' * 7000 + '末行'
        self.prepare(body)
        refs = [self.ref] + [self.append(i, str(i) + body) for i in range(2, 13)]
        args = dict(items=[self.ref] + [dict(action_id=ref['action_id']) for ref in refs[1:]], run_id='other')
        result = self.model_page(args, 14000)
        self.assertFalse(result['hasMore'])
        self.assertEqual(result['next'], 12)
        for index, (ref, page) in enumerate(zip(refs, result['items'], strict=True), 1):
            self.assertEqual(page['text'], (str(index) if index > 1 else '') + '开头\n末行')
            self.assertEqual((page['source']['actionId'], page['source']['runId']),
                             (ref['action_id'], ref['run_id']))

    def test_long_batch_returns_a_resumable_single_item_instead_of_spilling(self):
        text = '   😀"\\' * 12000
        self.prepare(text)
        refs = [self.ref, self.append(2, '短文')]
        result = self.model_page(dict(items=refs, view='head'), 2200)
        self.assertTrue(result['hasMore'])
        self.assertEqual(result['next'], 1)
        page = result['items'][0]
        self.assertTrue(page['hasMore'])
        next_page = self.reader(dict(self.ref, view='head', after=page['next'],
                                    evidence_revision=page['evidenceRevision']))
        self.assertTrue(text.startswith(page['text'] + next_page['text']))
        rest = self.model_page(dict(items=refs[result['next']:], view='head'), 5000)
        self.assertEqual(rest['items'][0]['text'], '短文')
        self.assertFalse(rest['hasMore'])

    def test_each_item_checks_role_run_version_and_retained_file(self):
        self.prepare('合法回执')
        other = self.append(2, '原始内容')
        args = dict(items=[dict(self.ref, run_id='unrelated'), dict(self.ref, evidence_revision='stale'),
                           other, self.ref, dict(action_id='unknown', run_id='run')])
        (self.dir / 'evidence-output' / (other['action_id'] + '.json')).write_bytes(b'{}')
        result = self.reader(args)
        self.assertEqual([item.get('code', 'ok') for item in result['items']],
                         ['wrong_run', 'evidence_changed', 'evidence_changed', 'ok', 'evidence_missing'])
        token = set_call(dict(current_call(), role='other'))
        try:
            denied = self.reader(dict(items=[self.ref]))
        finally:
            reset_call(token)
        self.assertFalse(denied['ok'])
        self.assertEqual(denied['items'][0]['code'], 'wrong_role')

    def test_live_and_archived_batch_cannot_reveal_a_revoked_second_source(self):
        self.prepare('普通回执', code=False)
        args = dict(items=[self.ref, self.append(2, '受限原文')], view='bookends')
        before = self.reader(args)
        self.assertEqual([p['text'] for p in before['items']], ['普通回执', '受限原文'])
        call = dict(id='query', function=dict(name=self.reader.name, arguments=json.dumps(args)))
        messages = [dict(role='assistant', tool_calls=[call]),
                    dict(role='tool', tool_call_id='query', content=json.dumps(before))]
        record = dict(original=dict(messages=messages), resourceScope=dict(resources=[]))
        def checkpoint(role):
            return context_archive._checked_message(self.repo, self.dir, self.thread, role, 'cp', 1,
                                                    {}, set(), record=record)[1]
        for role in ('executor', None):
            self.assertEqual(checkpoint(role), messages[-1])
        W.change_registry(lambda data: data['threads'][self.ident].update(
            workResource=dict(self.resource, permission='none')))
        after = self.reader(args)
        self.assertEqual(after['items'][0]['text'], '普通回执')
        self.assertEqual(after['items'][1]['code'], 'resource_denied')
        self.assertNotIn('受限原文', json.dumps(after, ensure_ascii=False))
        for role in ('executor', None):
            with self.assertRaises(W.Problem) as error:
                checkpoint(role)
            self.assertEqual(error.exception.code, 'resource_denied')


if __name__ == '__main__':
    unittest.main()
