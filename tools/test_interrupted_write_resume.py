"""中断真实的 L0 工具批次，核对重开后送到模型的请求和项目文件。"""

import json
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from loop import managed_checkouts, permissions, project_task_view, project_transaction, projects, task_input, workbench as W
from loop.session import Session
from loop.task_selection import TaskSelection
from tools import test_code_read_receipts as fixtures


class SimulatedExit(BaseException):
    """模拟进程在两次落盘之间退出，不经过正常的暂停和收尾。"""


class InterruptedWriteResumeTests(unittest.TestCase):
    def setUp(self):
        c = self.case = fixtures.CodeReadReceiptTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.enterContext(patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='0'))
        self.note = c.checkout / 'release-note.txt'

    def interrupt(self, at, *, second=None, draft=False, infer_directory=False):
        c = self.case
        permissions.change_preset(dict(mode='full', sandboxDraft=draft, expectedRevision=1, confirm=True), c.parent)
        c.session.task_input['readBindings'] = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session.save(taskInput=c.session.task_input, effectiveRequirements=dict(
            taskId='arithmetic', revision=1, entries=[dict(kind='goal', text='Update release notes.')]))

        def observe(event):
            if at == 'first' and event['act'] == 'action' and event.get('state') == 'completed':
                raise SimulatedExit()
            if at == 'batch' and event['act'] == 'tools_batch':
                raise SimulatedExit()

        def answer(n, _):
            if n == 1:
                args = dict(relative_path=self.note.name, text='Alpha', create=True)
                if not infer_directory:
                    args['resource_id'] = c.r['id']
                return 'write_project_file', args
            if at == 'request':
                raise SimulatedExit()
            self.fail('未在指定的写入事件上停下')

        # 让两个写操作来自同一次模型答复，保留真实的工具调度和证据落盘顺序。
        chat = c.provider.chat

        def batch(*args, **kwargs):
            reply = chat(*args, **kwargs)
            reply.tool_calls.append(dict(id='second', name='write_project_file', args=dict(
                resource_id=second or c.r['id'], relative_path=self.note.name if second else 'other.txt',
                text='Beta', create=True)))
            return reply

        # 两次运行在测试里共用进程。重开时不能沿用上个进程的工作视图和进程身份。
        with (patch.object(c.provider, 'chat', side_effect=batch), patch.object(c.session, 'on_event', observe),
              patch.dict(project_task_view._views), patch.dict(project_task_view._gates)):
            with self.assertRaises(SimulatedExit):
                c.replay(answer)
        if draft:
            with patch.object(W.RT, 'identity', return_value=None):
                project_transaction.recover(project_task_view.store())
        writes = [e['impact']['operationId'] for e in c.session.events()
                  if e['act'] == 'action' and e.get('state') == 'completed']
        self.assertEqual(len(writes), 1 if at == 'first' else 2)
        return writes

    def reopen(self, *, choice='resume:1', follow=None):
        c = self.case
        runtime = c.session.dir / 'runtime.json'
        W.atomic_json(runtime, dict(W.read(runtime), pid=0, state='completed'))
        question = 'Continue the work.' if choice == 'resume:1' else 'Start an independent task.'
        projects.prepare_turn(c.session.dir, question)
        reads = projects.read_bindings(projects.history_read_resources(c.parent).values())
        c.session = Session(c.session.dir)
        saved = c.session.load_for_resume()
        c.session.task_history_start = task_input.message_start(saved, 'new', c.session.dir)
        c.session.task_input = dict(id='current', revision=1, messageStart=c.session.task_history_start,
                                    readBindings=reads)
        c.session.task_selection = TaskSelection(saved, directory=c.session.dir, reads=reads)
        c.session.task_selection.text = question

        def answer(n, messages):
            if n == 1:
                return 'use_tool_group', dict(group='history', _modot_task=choice)
            if follow:
                return follow(n, messages)
            return ('read_task_requirements', {}) if n == 2 else 'Done.'

        packets = c.replay(answer)
        self.assertEqual(c.session.task_input['id'] == 'arithmetic', choice == 'resume:1')
        return packets

    @staticmethod
    def contents(packet):
        return '\n'.join(str(m.get('content') or '') for m in packet['messages'])

    def assert_receipts(self, packets, expected, *, writeback=None):
        # 工作状态也会包含 pending:<编号>。只认模型能看到的完整写入记录。
        for i, packet in enumerate(packets, 1):
            with self.subTest(request=i):
                rows = re.findall(r'\{[^{}]*"operationId"\s*:[^{}]*\}', self.contents(packet))
                facts = [json.loads(row) for row in rows if any(op in row for op in expected)]
                self.assertCountEqual([r['operationId'] for r in facts], expected)
                for row in facts:
                    path, origin, staged = expected[row['operationId']]
                    self.assertEqual(row['path'], path)
                    self.assertEqual(row.get('resourceId'), origin)
                    self.assertIs(row.get('staged'), staged)
                    if writeback:
                        self.assertEqual(row.get('writeback'), writeback)

    def test_exit_after_first_completed_action_before_batch_returns(self):
        operation, = self.interrupt('first')
        self.assertEqual(self.note.read_bytes(), b'Alpha')
        before = self.note.stat().st_mtime_ns
        packets = self.reopen()
        self.assertEqual(self.note.stat().st_mtime_ns, before)
        self.assertFalse((self.note.parent / 'other.txt').exists())
        self.assert_receipts(packets, {operation: (self.note.name, self.case.r['id'], False)})
        self.assertFalse(any('other.txt' in self.contents(p) for p in packets))

    def test_exit_during_next_request_keeps_both_writes_after_task_selection(self):
        writes = self.interrupt('request')
        other = self.note.parent / 'other.txt'
        before = [p.stat().st_mtime_ns for p in (self.note, other)]
        packets = self.reopen()
        self.assertEqual([p.read_bytes() for p in (self.note, other)], [b'Alpha', b'Beta'])
        self.assertEqual([p.stat().st_mtime_ns for p in (self.note, other)], before)
        self.assert_receipts(packets, {op: (p.name, self.case.r['id'], False)
                                       for op, p in zip(writes, (self.note, other))})

    def test_first_write_in_automatic_worktree_points_to_new_checkout(self):
        c = self.case
        self.enterContext(patch.object(managed_checkouts, 'checkout_root', return_value=c.root / 'worktrees'))
        status, result = c.call('POST', f'/{c.parent}/worktree-session',
                                dict(operation='auto', resourceId=c.r['id']))
        self.assertEqual(status, 200, result)
        projects.prepare_turn(c.session.dir, 'Update release notes.')
        operation, = self.interrupt('first')
        tree, = projects.scope(c.parent)['resources']
        self.assertNotEqual(tree['id'], c.r['id'])
        packets = self.reopen()
        self.assertFalse(self.note.exists())
        self.assertEqual((Path(tree['path']) / self.note.name).read_bytes(), b'Alpha')
        self.assert_receipts(packets, {operation: (self.note.name, tree['id'], False)})

    def test_omitted_directory_recovers_the_actual_write_target(self):
        operation, = self.interrupt('first', infer_directory=True)
        packets = self.reopen()
        self.assertEqual(self.note.read_bytes(), b'Alpha')
        self.assert_receipts(packets, {operation: (self.note.name, self.case.r['id'], False)})

    def test_new_task_does_not_inherit_interrupted_operations(self):
        writes = self.interrupt('batch')
        packets = self.reopen(choice='new')
        for packet in packets[1:]:
            self.assertFalse(any(op in self.contents(packet) for op in writes))

    def test_revoked_checkout_no_longer_supplies_write_history(self):
        writes = self.interrupt('batch')
        c = self.case
        permissions.change_preset(dict(mode='ask', expectedRevision=permissions.profile(c.parent)['revision']), c.parent)
        status, result = c.grant(permission='none', write=False, execute=False, confirm=True)
        self.assertEqual(status, 200, result)
        self.assertNotIn(c.r['id'], projects.history_read_resources(c.parent))
        for packet in self.reopen():
            text = self.contents(packet)
            self.assertFalse(any(item in text for item in (*writes, self.note.name, 'other.txt')))

    def check_two_roots(self, *, draft):
        c = self.case
        extra = c.root / 'extras'
        extra.mkdir()
        url = f"/api/v2/projects/{c.p['id']}/resources"
        status, item = W.handle('POST', url, {}, dict(path=str(extra), kind='code'), c.sv)
        self.assertEqual(status, 200, item)
        ids = [c.r['id'], item['id']]
        status, result = W.handle('POST', f'{url}/{ids[1]}/permission', {},
                                  dict(permission='read', write=True, execute=True, confirm=True), c.sv)
        self.assertEqual(status, 200, result)
        projects.set_scope(c.parent, dict(projectId=c.p['id'], resourceIds=ids), c.sv)
        projects.prepare_turn(c.session.dir, 'Update both projects.')
        writes = self.interrupt('batch', second=ids[1], draft=draft)
        paths = [self.note, extra / self.note.name]
        self.assertEqual([p.exists() for p in paths], [not draft, not draft])

        packets = self.reopen()
        # 核对任务选择、选回旧任务后和再次调用工具后的请求，不含最后的写回总结。
        self.assert_receipts(packets[:3], {op: (self.note.name, rid, draft) for op, rid in zip(writes, ids)})
        self.assertEqual([p.read_bytes() for p in paths], [b'Alpha', b'Beta'])

    def test_direct_writes_distinguish_the_same_name_in_two_roots(self):
        self.check_two_roots(draft=False)

    def test_staged_writes_distinguish_two_drafts_from_their_originals(self):
        self.check_two_roots(draft=True)

    def test_second_exit_after_publication_does_not_repeat_writeback(self):
        writes = self.interrupt('batch', draft=True)
        paths = [self.note, self.note.parent / 'other.txt']
        self.assertFalse(any(p.exists() for p in paths))

        def finish(_, messages):
            # 等待写回总结时退出。这一趟没有新增写入动作，只有上一趟的草稿。
            if all(p.exists() for p in paths):
                raise SimulatedExit()
            return 'Ready.'

        with self.assertRaises(SimulatedExit):
            self.reopen(follow=finish)
        self.assertEqual([p.read_bytes() for p in paths], [b'Alpha', b'Beta'])
        before = [p.stat().st_mtime_ns for p in paths]
        packets = self.reopen()
        self.assertEqual([p.stat().st_mtime_ns for p in paths], before)
        published = [r for e in self.case.session.events() if e['act'] == 'project_writeback'
                     for r in e['results'] if r['state'] == 'published']
        self.assertEqual(len(published), 1)
        self.assertCountEqual(published[0]['paths'], [p.name for p in paths])
        self.assert_receipts(packets, {op: (p.name, self.case.r['id'], True) for op, p in zip(writes, paths)},
                             writeback='published')

    def test_user_can_keep_editing_the_file_after_reopening(self):
        writes = self.interrupt('request')
        args = dict(resource_id=self.case.r['id'], relative_path=self.note.name)

        def follow(n, messages):
            if n == 2:
                return 'inspect_code', args
            if n == 3:
                read = json.loads(messages[-1]['content'])
                return 'edit_project_file', dict(args, old_text='Alpha', new_text='Alpha revised',
                                                 expected_revision=read['revision'])
            return 'Done.'

        packets = self.reopen(follow=follow)
        result = self.case.receipts(packets[-1])[-1]
        self.assertTrue(result['ok'])
        self.assertNotIn(result['operationId'], writes)
        self.assertEqual(self.note.read_bytes(), b'Alpha revised')
        self.assertEqual((self.note.parent / 'other.txt').read_bytes(), b'Beta')
