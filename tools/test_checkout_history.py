"""同一会话切换 Git 工作树后，核对公开答复与压缩记录的逐条回读。"""
import json
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from loop import (context_archive as archive, context_view, conversation_history, projects, task_handoff,
                  task_input, workbench as W)
from loop.context_manager import RequestBody, fingerprint
from loop.session import Session
from loop.tools import reset_call, set_call
from tools.test_conversations import ConversationFixture


class CheckoutHistoryTests(ConversationFixture, TestCase):
    def setUp(self):
        super().setUp()
        data = self.root / 'data'
        data.mkdir()
        for stub in (patch.object(W.P, 'data_root', return_value=data),
                     patch('loop.code_service.RuntimeView._resolve_sid', side_effect=self.sv._resolve_sid)):
            stub.start()
            self.addCleanup(stub.stop)
        repo = self.root / 'repo'
        repo.mkdir()
        ws = dict(path=str(repo))
        W.git(ws, ['init', '-b', 'dev'])
        W.git(ws, ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                   'commit', '--allow-empty', '-m', 'initial'])
        project = projects.route('POST', ['projects'], dict(path=str(repo), confirm=True))[1]
        self.origin = project['folderResourceId']
        thread = self.call('POST', body=dict(projectId=project['id'], worktreeMode='local'))[1]
        self.chat = thread['id']
        self.directory = self.root / self.chat
        self.workspace = W.workspace(projects.conversation(self.chat)['workspaceId'])['path']
        self.addCleanup(reset_call, set_call(dict(sessionId=self.chat, role='executor', runId='current')))

    def choose(self, operation, **kwargs):
        status, result = self.call('POST', f'/{self.chat}/worktree-session',
                                   dict(operation=operation, resourceId=self.origin, **kwargs))
        self.assertEqual(status, 200, result)
        return projects.snapshot(self.chat)

    def event(self, run='previous', **event):
        with (self.directory / 'events.jsonl').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(dict(event, run_id=run, role='executor')) + '\n')

    def request(self, at, snapshot, run='previous', **fields):
        W.atomic_json(self.directory / 'context-requests' / f'{run}-{at}.json',
                      dict(at=at, runId=run, role='executor', resourceScope=snapshot, **fields))

    def test_both_checkouts_keep_their_public_replies_searchable_and_readable(self):
        self.request(1, projects.snapshot(self.chat))
        self.event(seq=1, act='say', text='主目录答复', at=2)
        other = self.choose('create', name='B')
        self.request(3, other)
        self.event(seq=2, act='say', text='备选答复', at=4)
        for tree in (other['resources'][0]['id'], self.origin):
            self.choose('select', checkoutId=tree)
            items = conversation_history.search(self.workspace, kind='dialogue')['items']
            self.assertEqual([i['excerpt'] for i in items], ['备选答复', '主目录答复'])
            turns = archive.read_dialogue(self.workspace)['turns']
            self.assertEqual([t['text'] for t in turns], ['主目录答复', '备选答复'])
            for item in items:
                page = archive.read_dialogue(self.workspace, **item['read']['arguments'])
                self.assertEqual(page['text'], item['excerpt'])

    def attach(self, name):
        attachment = self.root / name
        attachment.write_bytes(b'test')
        route, rid = f'/{self.chat}/attachments', uuid4().hex
        for body in (dict(referencePath=str(attachment), importId=rid, staged=True), dict(activate=rid)):
            status, result = self.call('POST', route, body)
            self.assertEqual(status, 200, result)
        return rid

    def remove(self, rid):
        self.assertEqual(self.call('POST', f'/{self.chat}/attachments', dict(remove=rid))[0], 200)
        projects.snapshot(self.chat)

    def next_request(self, entries):
        session = Session(self.directory)
        session.run_id = 'current'
        session.executor_core = object()
        session.task_input = dict(id='current', kind='new', revision=1)
        session.recent_public_dialogue = entries
        body = RequestBody(dict(model='fixture', messages=[dict(role='user', content='接着说')]),
                           {0: (('currentSend', '接着说'),)})
        messages = context_view.project(session, 'executor', body)['messages']
        self.assertEqual(messages[-1]['content'], '接着说')
        block, = [m['content'] for m in messages if m['content'].startswith('[model-context:recent-public-dialogue]')]
        return json.loads(block.split('\n')[-1])['近期公开对话']

    def test_recent_reply_follows_its_actual_checkout_across_switches_and_reopen(self):
        self.request(1, projects.snapshot(self.chat))
        self.event(seq=1, at=1, act='user', text='新建目录核对算式')
        other = self.choose('create', name='B')['resources'][0]['id']
        self.request(2, projects.scope(self.chat)['lastRun'])
        self.event(seq=2, at=3, act='say', text='备选树已核对')
        self.event(seq=3, at=4, act='ask_human', question='需要复测吗？')
        for tree in (self.origin, other, self.origin):
            self.choose('select', checkoutId=tree)
            entries = task_input.recent_public_dialogue({}, self.directory)
            self.assertEqual(self.next_request(entries), [
                {'用户': '新建目录核对算式', '答复': '备选树已核对', '待答问题': '需要复测吗？'}])
            self.assertEqual(set(projects.history_read_resources(self.chat)), {tree})

    def test_next_request_rechecks_both_pending_question_and_end_reason(self):
        self.event(seq=1, at=1, act='user', text='请检查说明')
        self.request(1, projects.snapshot(self.chat))
        used, unused = self.attach('read.txt'), self.attach('unused.txt')
        self.request(2, projects.snapshot(self.chat))
        aid = uuid4().hex
        self.event(seq=2, act='action', action_id=aid, tool='read_project_resource',
                   args=dict(resource_id=used), state='completed', startedAt=3)
        self.request(4, projects.snapshot(self.chat), purpose='dialogue', omittedResults=0,
                     results=[dict(name='read_project_resource', actionId=aid, actionRunId='previous')])
        self.event(seq=3, at=5, act='ask_human', question='是否仍按原折扣？')
        self.event(seq=4, at=6, act='end', status='needs_human', why='原折扣六折')
        entries = task_input.recent_public_dialogue({}, self.directory)
        self.remove(unused)
        self.assertEqual(self.next_request(entries), [
            {'用户': '请检查说明', '待答问题': '是否仍按原折扣？', '状态': 'needs_human', '说明': '原折扣六折'}])
        self.remove(used)
        self.assertEqual(self.next_request(entries), [{'用户': '请检查说明', '状态': 'needs_human'}])

    def test_a_later_question_does_not_borrow_the_earlier_reply_scope(self):
        self.request(1, projects.snapshot(self.chat))
        self.event(seq=1, at=2, act='say', text='已核对项目')
        rid = self.attach('reference.txt')
        self.request(3, projects.snapshot(self.chat))
        self.event(seq=2, at=4, act='ask_human', question='原文怎么办？')
        entries = task_input.recent_public_dialogue({}, self.directory)
        self.remove(rid)
        self.assertEqual(self.next_request(entries), [{'答复': '已核对项目'}])

    def test_selected_task_checks_progress_and_conclusion_at_their_own_request(self):
        self.request(1, projects.snapshot(self.chat))
        self.event(seq=1, act='task_input', id='arithmetic')
        self.event(seq=2, at=2, act='say', toolPrelude=True, text='已核对目录')
        self.choose('create', name='另一棵树')
        used = self.attach('terms.txt')
        self.request(3, projects.snapshot(self.chat))
        self.event(seq=3, at=4, act='say', text='依据附加说明完成')
        self.choose('select', checkoutId=self.origin)
        _, statements, run_models, *_ = task_handoff._prior_work(self.directory, 'arithmetic', 'previous', 'current')
        facts = [dict(seq=1, runId='previous')]
        before = list(task_handoff._progress(facts, statements, run_models, self.directory, self.workspace))
        self.assertEqual(before, [dict(seq=3, 当时答复='依据附加说明完成'), dict(seq=2, 说明='已核对目录')])
        self.remove(used)
        after = list(task_handoff._progress(facts, statements, run_models, self.directory, self.workspace))
        self.assertEqual(after, [dict(seq=2, 说明='已核对目录')])

    def test_unverified_sources_use_the_request_at_reply_time(self):
        self.request(1, projects.snapshot(self.chat))
        self.event(seq=1, at=2, act='say', text='只读项目')
        rid = self.attach('note.txt')
        self.request(3, projects.snapshot(self.chat))
        self.event(seq=2, at=4, act='say', text='已读附件')
        item, = conversation_history.search(self.workspace, kind='dialogue', contains='附件')['items']
        self.remove(rid)
        items = conversation_history.search(self.workspace, kind='dialogue')['items']
        self.assertEqual([i['excerpt'] for i in items], ['只读项目'])
        self.assertEqual([t['text'] for t in archive.read_dialogue(self.workspace)['turns']], ['只读项目'])
        with self.assertRaises(W.Problem) as exc:
            archive.read_dialogue(self.workspace, **item['read']['arguments'])
        self.assertEqual(exc.exception.code, 'resource_denied')

    def test_withdrawing_only_an_unused_text_attachment_keeps_the_reply(self):
        used, unused = self.attach('read.txt'), self.attach('unused.txt')
        snapshot = projects.snapshot(self.chat)
        self.request(1, snapshot)
        aid = uuid4().hex
        self.event(seq=1, act='action', action_id=aid, tool='read_project_resource', startedAt=2,
                   args=dict(resource_id=used), state='completed')
        self.request(3, snapshot, purpose='dialogue', omittedResults=0,
                     results=[dict(name='read_project_resource', actionId=aid, actionRunId='previous')])
        self.event(seq=2, at=4, act='say', text='已读第一份说明')
        self.remove(unused)
        item, = conversation_history.search(self.workspace, kind='dialogue')['items']
        page = archive.read_dialogue(self.workspace, **item['read']['arguments'])
        self.assertEqual(page['text'], '已读第一份说明')
        self.remove(used)
        self.assertEqual(archive.read_dialogue(self.workspace)['turns'], [])
        self.assertEqual(conversation_history.search(self.workspace, kind='dialogue')['items'], [])

    def test_a_later_reply_can_still_quote_an_earlier_read(self):
        rid = self.attach('notes.txt')
        snapshot = projects.snapshot(self.chat)
        self.request(1, snapshot, purpose='dialogue', omittedResults=0, results=[])
        self.event(seq=1, act='say', text='还没读取', at=2)
        self.event(seq=2, act='action', action_id=uuid4().hex, tool='read_project_resource',
                   args=dict(resource_id=rid), state='completed', startedAt=3)
        for index, run in enumerate(('second', 'third'), 4):
            self.request(index, snapshot, run=run, purpose='dialogue', omittedResults=0, results=[])
            self.event(seq=index-1, run=run, act='say', text='依据上轮资料续答', at=index+0.5)
        self.remove(rid)
        with patch.object(archive, '_first_resource_uses', wraps=archive._first_resource_uses) as lookup:
            items = conversation_history.search(self.workspace, kind='dialogue')['items']
        lookup.assert_called_once()
        self.assertEqual([i['excerpt'] for i in items], ['还没读取'])

    def test_inline_image_without_tool_calls_is_still_revoked(self):
        import base64
        from io import BytesIO
        from PIL import Image

        stream = BytesIO()
        Image.new('RGB', (5, 3), 'blue').save(stream, format='PNG')
        status, item = self.call('POST', f'/{self.chat}/attachments',
                                 dict(name='image.png', data=base64.b64encode(stream.getvalue()).decode()))
        self.assertEqual(status, 200, item)
        self.request(1, projects.snapshot(self.chat), purpose='dialogue', omittedResults=0, results=[])
        self.event(seq=1, act='say', text='蓝色', at=2)
        self.assertEqual(len(archive.read_dialogue(self.workspace)['turns']), 1)
        self.remove(item['id'])
        self.assertEqual(archive.read_dialogue(self.workspace)['turns'], [])

    def checkpoint(self, *, group_ranges=(), end=5):
        current = self.choose('create', name='B')
        messages = [dict(role='user', content='请求')]
        for rid in (self.origin, current['resources'][0]['id']):
            fn = dict(name='inspect_code', arguments=json.dumps(dict(resource_id=rid)))
            messages.extend([dict(role='assistant', tool_calls=[dict(id=rid, function=fn)]),
                             dict(role='tool', content='原始记录', tool_call_id=rid)])
        groups = [dict(firstIndex=start, endExclusive=stop) for start, stop in group_ranges]
        record = dict(id=uuid4().hex, runId='previous', role='executor', resourceScope=current,
                      original=dict(messages=messages), handoff=dict(retiredGroups=groups),
                      workSummary=dict(archive=dict(end_message_index=end)))
        record['sourceVersion'] = fingerprint(record['original'])
        record['recordVersion'] = fingerprint(record)
        W.atomic_json(self.directory / 'context-checkpoints' / f"cp-{record['id']}.json", record)
        self.event(seq=1, act='context_compaction', state='completed', checkpointId=record['id'])
        item, = conversation_history.search(self.workspace, kind='checkpoint')['items']
        return item, record['id']

    def test_checkpoint_recommends_an_authorized_message_after_a_parked_source(self):
        item, ident = self.checkpoint()
        self.assertEqual(item['access'], 'available')
        self.assertEqual(item['firstIndex'], 3)
        result = archive.tool_read(self.workspace, **item['read']['arguments'])
        self.assertIn('inspect_code', result['text'])
        for index in (1, 2):
            with self.assertRaises(W.Problem) as exc:
                archive.tool_read(self.workspace, ident, index)
            self.assertEqual(exc.exception.code, 'resource_denied')

    def test_search_can_reach_the_second_retired_group(self):
        item, _ = self.checkpoint(group_ranges=[(1, 3), (3, 5)])
        self.assertEqual(item['access'], 'available')
        self.assertEqual((item['firstIndex'], item['endExclusive'], item['retiredGroupCount']), (3, 5, 2))
        self.assertTrue(archive.tool_read(self.workspace, **item['read']['arguments'])['ok'])

    def test_search_never_uses_a_message_outside_the_retired_span(self):
        item, _ = self.checkpoint(end=3)
        self.assertEqual(item['access'], 'resource_denied')
        self.assertNotIn('read', item)

    def test_search_ignores_readable_messages_outside_retired_groups(self):
        item, _ = self.checkpoint(group_ranges=[(1, 3)])
        self.assertEqual(item['access'], 'resource_denied')
        self.assertNotIn('read', item)
