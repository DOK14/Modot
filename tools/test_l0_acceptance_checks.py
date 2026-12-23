"""Acceptance assurance through native L0 and the hosted workroom."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
import uuid

from loop import check_sessions, code_service, delivery_review, evidence, workbench
from loop.completion_review import actionable
from loop.native_entry import NativeEntry
from loop.progress import _completion_check_text
from loop.provider import MockProvider
from loop.tools import current_call, default_registry, reset_call, set_call
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


ZERO_EXIT_TEST = '''\
import unittest
from calc import clamp

class BoundaryTests(unittest.TestCase):
    def test_lower_bound(self):
        self.assertEqual(clamp(-1, lower=0), 0)

suite = unittest.TestSuite([BoundaryTests('test_lower_bound')])
unittest.TextTestRunner(verbosity=2).run(suite)
'''


class AcceptanceCheckTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.code = self.setup_code()
        workbench.safe_git(self.ws, ['switch', '-c', 'agent/boundary-check'])
        self.replace_clamp('value')
        self.session.task_input = dict(id='boundary-check', revision=1, kind='new')
        self.entry = NativeEntry(self.session, self.execution_root, lambda: False)
        self.addCleanup(self.entry.close)
        self.registry = default_registry(self.execution_root)
        self.entry.prepare(self.registry, 'BASE', 'BASE', self.session.task_input, None,
                           'Clamp at the declared lower bound.', [], None)
        self.receipts = []
        self.summaries = []
        self.registry.get('run_project_check').fn = self.hosted_check

    def replace_clamp(self, expression):
        (self.code/'calc.py').write_text(f'def clamp(value, lower):\n    return {expression}\n', encoding='utf8')

    def hosted_check(self, **args):
        context = current_call()
        started = check_sessions.start(self.execution_root, context, args, self.session.dir)
        final = started
        if check_sessions.pending(started):
            final = check_sessions.query(self.execution_root, context, dict(
                resource_id=self.r['id'], operation_id=started['operationId'], wait_ms=30000))
        self.receipts.append((started, final, context))
        self.summaries.append(code_service.executor_verification(self.t['id'], context['runId']))
        return final

    def check_call(self, script=ZERO_EXIT_TEST):
        return dict(tool='run_project_check', args=dict(resource_id=self.r['id'], script=script,
                    purpose='acceptance', timeout=30, yield_time_ms=0))

    def run_task(self, script):
        provider = MockProvider(script)
        with patch.dict(os.environ, HARNESS_L0_COMPLETION_REVIEW='1'):
            result = self.entry.run('Clamp at the declared lower bound.', provider, self.registry,
                                    lambda: dict(ok=True), session=self.session)
        return result, provider

    def save_audit(self, name, value):
        if directory := os.environ.get('HARNESS_TEST_ACCEPTANCE_AUDIT'):
            (Path(directory)/name).write_text(json.dumps(value, indent=2) + '\n', encoding='utf8')

    def test_zero_exit_with_unittest_failure_enters_one_bounded_review(self):
        query = dict(tool='read_check_output', args=dict(resource_id=self.r['id'],wait_ms=30000))
        launches, replies = [], []

        def start(**args):
            context = current_call()
            value = check_sessions.start(self.execution_root, context, args, self.session.dir)
            launches.append((value, context))
            query['args']['operation_id'] = value['operationId']
            return value

        def read(**args):
            value = check_sessions.query(self.execution_root, current_call(), args)
            replies.append(value)
            return value

        self.registry.get('run_project_check').fn = start
        self.registry.get('read_check_output').fn = read
        run, provider = self.run_task([self.check_call('import time\ntime.sleep(.3)\n' + ZERO_EXIT_TEST),
                                       query, dict(text='Initial draft'),
                                       dict(text='The boundary assertion still fails.')])
        started, context = launches[0]
        final, = replies
        self.assertTrue(check_sessions.pending(started))
        self.assertEqual(final['execution']['exitCode'], 0)
        self.assertEqual(final['execution']['state'], 'completed')
        self.assertEqual(final['diagnostics']['testReport']['state'], 'failed')
        steps = [e for e in run['actions'] if e['act']=='completion_review']
        self.assertEqual([e['status'] for e in steps], ['started','finished'])
        self.assertEqual(run['status'], 'success')
        self.assertEqual(provider.i, 4)
        self.assertEqual(len(launches), 1)
        self.assertEqual(final['verification']['status'], 'failed')
        self.assertEqual(steps[0]['failures'][0]['operationId'], final['operationId'])
        self.assertIn('test_lower_bound', '\n'.join(provider.seen[-1]['texts']))
        self.assertEqual((steps[-1]['modelRequests'],steps[-1]['checkRequests']), (1,0))
        self.assertLessEqual(steps[-1]['elapsedMs'], 60000)
        self.assertIn('命令退出 0，断言失败', _completion_check_text(steps[-1]['verification']['codeChecks']))
        self.assertEqual(len([e for e in run['actions'] if e['act']=='say' and e.get('roleSummary')]), 1)
        token = set_call(context)
        try:
            queried = check_sessions.query(self.execution_root, context, dict(
                resource_id=self.r['id'], operation_id=started['operationId'], after=0))
        finally:
            reset_call(token)
        self.assertEqual(queried['execution'], final['execution'])
        self.assertEqual(queried['verification'], final['verification'])
        self.assertIn('AssertionError: -1 != 0', queried['text'])
        detail = evidence.detail(self.t['id'], context['actionId'], self.sv)
        proof = dict(actionId=context['actionId'], evidenceRevision=detail['evidenceRevision'])
        target = dict(kind='code', id=self.r['id'], revision=final['execution']['sourceRevision'])
        self.assertEqual(delivery_review.automatic_result(self.t['id'], proof, target, self.sv), 'failed',
                         {key:detail[key] for key in ('state','output','impact')})
        self.save_audit('zero-exit-review.json', dict(operationId=final['operationId'],
            execution=final['execution'], report=final['diagnostics']['testReport'], review=steps,
            modelRequests=provider.i, actualChecks=len(launches)))

    def test_same_assertion_has_distinct_failed_and_repaired_versions(self):
        from loop import permissions

        # 本例要核对暂存版本与最终写回回执，只为当前会话开启沙箱草稿。
        sid = self.t['id']
        permissions.change_preset(dict(sandboxDraft=True, expectedRevision=permissions.profile(sid)['revision']), sid)
        original = self.code/'calc.py'
        fix = dict(tool='write_project_file', args=dict(resource_id=self.r['id'], relative_path='calc.py',
                   expected_revision=workbench.digest(original.read_bytes()),
                   text='def clamp(value, lower):\n    return max(value, lower)\n'))
        other = ZERO_EXIT_TEST.replace('test_lower_bound','test_positive').replace('clamp(-1, lower=0), 0',
                                                                                  'clamp(7, lower=0), 7')
        run, provider = self.run_task([self.check_call(), fix, self.check_call(other), self.check_call(),
                                       dict(text='Verified the original boundary assertion.')])
        self.assertEqual(run['status'], 'success')
        self.assertEqual(provider.i, 5)
        self.assertEqual(len(self.receipts), 3)
        (_, failed, red_context), (_, different, _), (_, passed, _) = self.receipts
        # The writeback receipt closes the overlay. The recorded verification is
        # about that exact stage; a fresh query now observes the live checkout.
        summary = run['verify']['codeChecks']
        receipt, = self.session.load()['projectWriteback']
        self.assertEqual(receipt['state'], 'published')
        self.assertEqual(receipt['revision'], passed['execution']['sourceRevision'])
        self.assertEqual(receipt['test']['processId'], passed['execution']['processId'])
        self.assertIn('max(value, lower)', original.read_text(encoding='utf8'))
        repairs = summary['resources'][0]['assertionRepairs']
        self.assertEqual(len(repairs), 1)
        self.assertEqual(failed['diagnostics']['testReport']['state'], 'failed')
        self.assertEqual(passed['diagnostics']['testReport']['state'], 'passed')
        self.assertEqual(repairs[0]['selector'], '__main__.BoundaryTests.test_lower_bound')
        self.assertEqual(repairs[0]['before']['operationId'], failed['operationId'])
        self.assertEqual(repairs[0]['after']['operationId'], passed['operationId'])
        self.assertNotEqual(repairs[0]['before']['revision'], repairs[0]['after']['revision'])
        self.assertNotEqual(different['operationId'], repairs[0]['after']['operationId'])
        self.replace_clamp('value')
        live = code_service.executor_verification(self.t['id'], red_context['runId'])
        self.assertNotEqual(live['resources'][0]['revision'], receipt['revision'])
        self.assertFalse(live['resources'][0].get('assertionRepairs'))
        interim = self.summaries[1]['resources'][0]
        self.assertFalse(interim.get('assertionRepairs'))
        self.assertTrue(any(gap['operationId']==failed['operationId'] and gap['kind']=='assertion'
                            for gap in interim['pending']))
        self.assertEqual([e['status'] for e in run['actions'] if e['act']=='completion_review'], ['skipped'])
        self.save_audit('same-assertion.json', dict(repair=repairs[0],
            before=failed['execution'], after=passed['execution'],
            unrelatedOperation=different['operationId'], actualChecks=len(self.receipts)))

    def test_logs_empty_skipped_and_preparation_failure_add_no_assertion_review(self):
        empty = 'import unittest\nunittest.TextTestRunner().run(unittest.TestSuite())'
        skipped = ZERO_EXIT_TEST.replace('    def test_lower_bound', '    @unittest.skip("fixture skip")\n    def test_lower_bound')
        calls = [self.check_call(s) for s in ('print("FAIL plain diagnostic")', empty, skipped,
                                              'import fixture_package_that_does_not_exist')]
        calls[0]['args']['purpose'] = 'exploration'
        run, provider = self.run_task([*calls, dict(text='Report the observations.')])
        self.assertEqual(provider.i,5)
        self.assertEqual([e['status'] for e in run['actions'] if e['act']=='completion_review'], ['skipped'])
        reports = [out['diagnostics']['testReport'] for _,out,_ in self.receipts]
        self.assertEqual([r['state'] for r in reports], ['not_reported','no_tests','all_skipped','not_reported'])
        self.assertTrue(all(not r.get('cases') for r in reports))
        self.assertTrue(self.receipts[-1][1]['environmentBlocker'])
        self.save_audit('non-assertion-reports.json', dict(reports=reports, review='skipped'))

    def test_same_condition_command_success_does_not_clear_unobserved_assertion(self):
        run_id = uuid.uuid4().hex

        def invoke(script, environment_id):
            context = dict(sessionId=self.t['id'], runId=run_id, actionId=uuid.uuid4().hex,
                           tool='run_project_check', role='executor', nativeExecutor=True,
                           logicalTaskId='boundary-check', demandRevision=1)
            token = set_call(context)
            try:
                return self.hosted_check(**self.check_call(script)['args'], environment_id=environment_id)
            finally:
                reset_call(token)

        ready = invoke('print("prepared")', 'new')
        environment_id = ready['process']['environmentId']
        script = '''\
import os
from pathlib import Path
marker = Path(os.environ['MODOT_TEST_ENV']) / 'already-observed'
if marker.exists():
    print('check reported no assertions this time')
    raise SystemExit(0)
marker.touch()
''' + ZERO_EXIT_TEST
        failed = invoke(script, environment_id)
        unreported = invoke(script, environment_id)
        self.assertNotEqual(failed['process']['id'], unreported['process']['id'])
        self.assertEqual(failed['execution']['sourceRevision'], unreported['execution']['sourceRevision'])
        self.assertEqual(failed['verification']['status'], 'failed')
        self.assertEqual(unreported['diagnostics']['testReport']['state'], 'not_reported')
        self.assertEqual([item['operationId'] for item in actionable(self.summaries[-1],{})], [failed['operationId']])
        self.save_audit('same-condition.json', dict(failed=failed['operationId'], unreported=unreported['operationId'],
            sourceRevision=failed['execution']['sourceRevision'], environmentId=environment_id))
