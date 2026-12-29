"""A staged project's final answer must follow the actual checkout receipt."""
import os
import unittest
from unittest.mock import patch
from loop import code_service, workbench as W
from loop.native_entry import NativeEntry
from loop.provider import MockProvider, Msg, Reply
from loop.tools import default_registry
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


class ProjectDelivery(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def execute(self, script, *, limit=0, offline=False, review=False, after_test=None, verifier=None):
        from loop import permissions as PERM
        folder = self.setup_code()
        cur_prof = PERM.profile(self.t['id'])
        PERM.change_preset(dict(sandboxDraft=True, expectedRevision=cur_prof['revision']), session=self.t['id'])
        W.safe_git(self.ws, ['switch', '-C', 'master'])
        target = folder / 'new.txt'
        if script is not None:
            (folder / 'verify.py').write_text(script, encoding='utf8')
        self.session.task_input = dict(id='delivery', revision=1, kind='new')
        entry = NativeEntry(self.session, self.execution_root, lambda: False)
        self.addCleanup(entry.close)
        registry = default_registry(self.execution_root)
        entry.prepare(registry, '', '', self.session.task_input, None, 'Create new.txt.', [], None)
        rid = self.r['id']
        provisional = 'UNPUBLISHED-CANDIDATE.'
        provider = MockProvider([
            dict(tool='write_project_file', args=dict(resource_id=rid,relative_path='new.txt',text='candidate',create=True)),
            *([dict(tool='run_project_shell', args=dict(resource_id=rid, argv=['python', 'verify.py']))]
              if script is not None else []),
            *([after_test(rid)] if after_test else []),
            dict(text=provisional)])
        original = provider.chat
        closing = []
        def respond(messages, tools, **kwargs):
            if any('[project-writeback]' in str(m.content) for m in messages):
                closing.append((tools, target.read_text() if target.exists() else None))
                if offline:
                    raise OSError('relay unavailable')
                return Reply(text='Done with the inspected project.' if target.exists() else 'I already shipped everything.')
            return original(messages, tools, **kwargs)
        provider.chat = respond
        with patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='1' if review else '0'):
            result = entry.run('Create new.txt.',provider,registry,verifier or (lambda: dict(ok=True)),
                               session=self.session,max_turns=limit)
            entry.settle(result)
        events = list(self.session.events())
        published = [e for e in events if e['act']=='project_writeback']
        answers = [e for e in events if e['act']=='say' and e.get('roleSummary')]
        ends = [e for e in events if e['act']=='end']
        self.assertEqual((len(published),len(answers),len(ends)),(1,1,1))
        self.assertLess(published[0]['seq'],answers[0]['seq'])
        self.assertLess(answers[0]['seq'],ends[0]['seq'])
        self.assertEqual(answers[0]['text'],result['final'])
        self.assertEqual(self.session.load()['final'],result['final'])
        self.assertNotIn(provisional, str([e.get('text') for e in events if e['act'] in ('say','delta')]))
        receipt = published[0]['results'][0]
        self.assertTrue(receipt['revision'].startswith('stage:'))
        self.assertEqual(receipt['paths'],['new.txt'])
        self.assertEqual(receipt['test'].get('exitCode'), 0 if script is not None else None)
        self.assertNotIn('I already shipped everything.',result['final'])
        return result,receipt,closing

    def test_custom_counts_are_reported_without_blocking_writeback(self):
        result,row,calls=self.execute("print('24 checks, 0 failed')")
        self.assertEqual(calls,[([],'candidate')])
        self.assertEqual((row['state'],row['test']['state']),('published','not_reported'))
        self.assertIn('已写回',result['final'])
        self.assertIn('24 checks, 0 failed',result['final'])

    def test_zero_exit_explicit_failure_is_reported_without_blocking_writeback(self):
        result,row,calls=self.execute("print('RESULT: FAILED: file is CRLF, no lone LF')", review=True)
        self.assertEqual(calls,[([],'candidate')])
        self.assertEqual(row['state'],'published')
        self.assertEqual(row['test']['state'],'failed')
        self.assertIn('RESULT: FAILED',result['final'])

    def test_unavailable_verifier_does_not_prevent_writeback(self):
        result, row, calls = self.execute(None, verifier=lambda: dict(ok=False, blocked=True, reason='missing verifier'))
        self.assertEqual(calls, [([], 'candidate')])
        self.assertEqual((result['status'], row['state'], row['test']['state']), ('success', 'published', 'not_run'))
        self.assertIn('可在「草稿与产物」中回滚', result['final'])

    def test_verified_checkout_precedes_final_request(self):
        test="import unittest\nfrom pathlib import Path\nclass T(unittest.TestCase):\n def test_file(self): self.assertEqual(Path('new.txt').read_text(),'candidate')\nunittest.main()"
        result,row,calls=self.execute(test)
        self.assertEqual(calls,[([],'candidate')])
        self.assertEqual((row['state'],row['test']['state']),('published','passed'))
        self.assertEqual(row['test']['processId'],row['verificationProcess'])
        self.assertEqual(row['test']['revision'],row['revision'])

    def test_budget_uses_receipt_without_republishing_the_draft(self):
        result,row,calls=self.execute("print('24 checks, 0 failed')",limit=3)
        self.assertEqual(calls,[])
        self.assertEqual(row['state'],'published')
        self.assertIn('已写回',result['final'])

    def test_network_failure_still_has_one_factual_answer(self):
        result,row,calls=self.execute("print('24 checks, 0 failed')",offline=True)
        self.assertEqual(calls,[([],'candidate')])
        self.assertIn('已写回',result['final'])

    def test_inspection_after_custom_summary_preserves_last_test(self):
        def inspect(rid):
            return dict(tool='run_project_shell', args=dict(resource_id=rid, argv=['python', '-V']))
        result, row, _ = self.execute("print('24 checks, 0 failed')", after_test=inspect)
        self.assertEqual(row['test']['log'], ['24 checks, 0 failed'])
        self.assertIn('已写回', result['final'])

    def test_log_failure_overrides_green_count_and_survives_log_tail(self):
        output = ['RESULT: FAILED: prerequisite', 'Ran 1 test in 0.1s', 'OK', 'done']
        with patch.object(code_service, '_check_log_lines', return_value=[(i, 0, t) for i,t in enumerate(output, 1)]):
            diagnostics = code_service.check_diagnostics(dict(process=dict(id='probe')))
        self.assertEqual(diagnostics['testReport']['state'], 'failed')
        self.assertEqual(diagnostics['outputFailure']['line'], 1)
        self.assertEqual(diagnostics['counts'], {'passed': 1})

    def test_edit_after_passing_check_reports_which_version_was_tested(self):
        test = ("from pathlib import Path\nimport unittest\n"
                "class T(unittest.TestCase):\n def test_value(self): self.assertTrue(Path('new.txt').is_file())\n"
                "unittest.main()")
        def edit(rid):
            return dict(tool='edit_project_file', args=dict(resource_id=rid, relative_path='new.txt',
                        expected_revision=W.digest(b'candidate'), old_text='candidate', new_text='changed after test'))
        result, row, calls = self.execute(test, after_test=edit)
        self.assertEqual(calls, [([], 'changed after test')])
        self.assertEqual(row['state'], 'published')
        self.assertEqual(row['test']['state'], 'passed')
        self.assertNotEqual(row['test']['revision'], row['revision'])
        self.assertIn('测试对应之前的暂存版本', result['final'])

    def test_read_only_answer_needs_no_writeback_request(self):
        self.setup_code()
        self.session.task_input = dict(id='read-only', revision=1, kind='new')
        entry = NativeEntry(self.session, self.execution_root, lambda: False)
        self.addCleanup(entry.close)
        registry = default_registry(self.execution_root)
        entry.prepare(registry, '', '', self.session.task_input, None, 'Read only.', [], None)
        provider = MockProvider([dict(text='Read-only answer.')])
        run = entry.run('Read only.', provider, registry, lambda: dict(ok=True), session=self.session)
        self.assertEqual(run['final'], 'Read-only answer.')
        self.assertEqual(len(provider.seen), 1)
        self.assertFalse(any(e['act'] == 'project_writeback' for e in self.session.events()))

    def test_resume_after_receipt_and_public_answer_does_not_replay(self):
        self.setup_code()
        self.session.task_input = dict(id='resume', revision=1, kind='new')
        run_id = 'a' * 32
        rows = [dict(resourceId=self.r['id'], state='discarded', reason='缺少测试回执')]
        self.session.save(projectWriteback=rows, projectWritebackRunId=run_id,
                          projectWritebackBoundary=dict(status='success', turns=3, why=''))
        self.session.emit('project_writeback', run_id=run_id, results=rows)
        self.session.emit('say', roleSummary=True, run_id=run_id, projectWritebackRunId=run_id,
                          text='此前已确认没有写回。', turn=4)
        entry = NativeEntry(self.session, self.execution_root, lambda: False)
        self.addCleanup(entry.close)
        registry = default_registry(self.execution_root)
        entry.prepare(registry, '', '', self.session.task_input, None, 'Resume.', [], None)
        provider = MockProvider([])
        with patch.object(self.session, 'owned_run_id', return_value=run_id):
            result = entry.run('Resume.', provider, registry, lambda: dict(ok=True), session=self.session,
                               resume_msgs=[Msg('user', 'Resume.')])
        self.assertEqual(provider.seen, [])
        self.assertEqual((result['status'], result['final']), ('error', '此前已确认没有写回。'))
        events = self.session.events()
        for kind in ('end', 'project_writeback', 'say'):
            self.assertEqual(sum(e['act'] == kind for e in events), 1)

    def test_writeback_request_keeps_executor_budget_and_its_own_context(self):
        from loop.context_inspection import active_request, writeback_request
        from loop.execution_policy import BudgetProvider
        session = object()
        observed = []

        class Provider:
            def chat(self, *args, **kwargs):
                observed.append(active_request.get())
                return Reply(text='ok')

        wrapped = BudgetProvider(Provider(), session, 'executor')
        with patch('loop.execution_policy.consume') as budget, patch('loop.memory_runtime.delivered') as memory:
            with writeback_request():
                wrapped.chat([], [])
            wrapped.chat([], [])
        self.assertEqual(observed, [(session, 'project-writeback'), (session, 'executor')])
        self.assertEqual([c.args[1] for c in budget.call_args_list], ['executor', 'executor'])
        self.assertEqual([c.args[1] for c in memory.call_args_list], ['project-writeback', 'executor'])

    def test_unchanged_rows_and_length_truncated_closing_reply_do_not_destroy_answer(self):
        from loop import project_delivery
        unchanged = [dict(resourceId='r1', state='unchanged', paths=['a.py'])]
        received = []
        class ReconcileProvider:
            def chat(self, messages, tools, should_stop=None):
                received.append(messages)
                return Reply(text='排查分析：a.py 实际未产生差异，保持原状。')
        # B6：unchanged 不作为 held（保留原草稿用于核对），但必须走收尾核对，避免未经核实的草稿误报已写回。
        text, sent = project_delivery.close_answer(
            ReconcileProvider(), '排查问题', '已把 calc.py 修成相加，并写回项目目录。', unchanged, '[project-writeback]\n{"state":"unchanged"}',
            can_request=True, stop=lambda: False, review=None, record=lambda *a, **k: None, turn=1,
        )
        self.assertEqual(sent, 1)
        self.assertEqual(len(received), 1)
        self.assertIn('保持原状', text)
        self.assertNotIn('已把 calc.py 修成相加', text)
        # 无法请求模型时只吐客观回执，绝不直接放行未经核实的草稿。
        fallback_text, fallback_sent = project_delivery.close_answer(
            ReconcileProvider(), '排查问题', '已把 calc.py 修成相加，并写回项目目录。', unchanged, '[project-writeback]\n{"state":"unchanged"}',
            can_request=False, stop=lambda: False, review=None, record=lambda *a, **k: None, turn=1,
        )
        self.assertEqual(fallback_sent, 0)
        self.assertNotIn('已把 calc.py 修成相加', fallback_text)

        published = [dict(resourceId='r1', state='published', paths=['a.py'], revision='stage:1')]
        truncated = project_delivery.answer_text(
            published, Reply(text='这是很长的修复总结正文', finish_reason='length'), advice=None
        )
        self.assertIn('这是很长的修复总结正文', truncated)
        self.assertIn('已写回', truncated)
