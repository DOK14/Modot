"""Compare actual native check execution evidence across receipt implementations."""
import json
import os
from pathlib import Path
import unittest
import uuid

from loop import check_sessions as checks, code_service as code, workbench
from loop.tools import reset_call, set_call
from loop.verification_workspace import cleanup
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture


def verifier(body):
    return ('import unittest\n\nclass Check(unittest.TestCase):\n' + body
            + '\n\nif __name__ == "__main__":\n    unittest.main()\n')


SMOKE = verifier('    def test_sum(self):\n        self.assertEqual(2 + 3, 5)')
BOUNDARY = verifier('    def test_sum(self):\n        self.assertEqual(2 + 3, 5)\n'
                    '    def test_empty(self):\n        self.assertEqual(sum([]), 0)')
BROKEN = verifier('    def test_fixture(self):\n        self.assertEqual(1, 2, "FIXTURE_FAILURE")')
REPAIRED = verifier('    def test_fixture(self):\n        self.assertEqual(2, 2, "FIXTURE_FAILURE")')


class ReceiptQualityTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.addCleanup(cleanup)
        self.code = self.setup_code()
        workbench.safe_git(self.ws, ['switch', '-c', 'agent/receipt-quality'])
        self.run_id = 'c' * 32

    def run_check(self, script, *, action=None, **options):
        context = dict(sessionId=self.t['id'], runId=self.run_id, actionId=action or uuid.uuid4().hex,
                       tool='run_project_check', role='executor', nativeExecutor=True,
                       logicalTaskId='receipt-quality', demandRevision=1)
        token = set_call(context)
        try:
            args = dict(resource_id=self.r['id'], script=script, timeout=30, yield_time_ms=30000, **options)
            value = checks.start(self.execution_root, context, args, self.session.dir)
            if checks.pending(value):
                value = checks.query(self.execution_root, context, dict(
                    resource_id=self.r['id'], operation_id=value['operationId'], wait_ms=10000))
            op = code.operation(self.t['id'], value['operationId'])
            self.assertTrue(value['execution']['executed'], value)
            self.assertEqual(op['source']['actionId'], context['actionId'])
            self.assertEqual(op['result']['execution'], value['execution'])
            self.assertEqual(op['result']['verification'], value['verification'])
            self.assertEqual(op['beforeRevision'], value['verification']['revision'])
            return op, context['actionId']
        finally:
            reset_call(token)

    def test_requested_rechecks_execute_and_record_individual_verdicts(self):
        baseline, _ = self.run_check(SMOKE)
        repeated, action = self.run_check(SMOKE)
        transport, _ = self.run_check(SMOKE, action=action)
        broader, _ = self.run_check(BOUNDARY)
        samples = [
            self.run_check(verifier('    def test_sample(self):\n        import random\n'
                                    f'        self.assertIn(random.Random({seed}).randint(1, 4), range(1, 5))'))[0]
            for seed in (13, 27)
        ]
        failure, _ = self.run_check(BROKEN)
        repaired, _ = self.run_check(REPAIRED)
        fresh, _ = self.run_check(SMOKE, environment_id='new')
        summary = code.executor_verification(self.t['id'], self.run_id)
        visible = {check['operationId']: check for resource in summary['resources'] for check in resource['checks']}
        self.assertEqual(visible[failure['id']]['status'], 'failed')
        self.assertEqual(visible[repaired['id']]['status'], 'passed')
        self.assertFalse(visible[failure['id']]['replaced'])

        (self.code/'calc.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf8')
        updated, _ = self.run_check(SMOKE)
        self.assertNotEqual(updated['beforeRevision'], baseline['beforeRevision'])
        same_source = [baseline,repeated,broader,*samples,failure,repaired,fresh]
        self.assertTrue(all(op['beforeRevision']==baseline['beforeRevision'] for op in same_source))
        self.assertEqual(transport['id'], repeated['id'])
        self.assertEqual(transport['processId'], repeated['processId'])
        all_runs = [*same_source, updated]
        self.assertEqual(len({op['id'] for op in all_runs}), 9)
        self.assertEqual(len({op['processId'] for op in all_runs}), 9)
        fresh_environment = fresh['result']['process'].get('environmentId')
        self.assertTrue(fresh_environment)
        self.assertNotEqual(fresh_environment, baseline['result']['process'].get('environmentId'))
        self.assertIn('FIXTURE_FAILURE', failure['result']['diagnostics']['firstFailure']['text'])
        expected = [('passed',1),('passed',1),('passed',2),('passed',1),('passed',1),
                    ('failed',1),('passed',1),('passed',1),('passed',1)]
        rows = []
        for op, (verdict, count) in zip(all_runs, expected, strict=True):
            facts = op['result']
            counts = facts['diagnostics']['counts']
            self.assertEqual(facts['verification']['status'], verdict)
            self.assertEqual(counts.get(verdict), count)
            self.assertEqual(facts['execution']['exitCode'], int(verdict=='failed'))
            rows.append(dict(verdict=verdict, counts=counts, exitCode=facts['execution']['exitCode'],
                             scriptHash=op['target']['scriptHash'], argv=op['target']['argv'],
                             revisionChanged=op['beforeRevision']!=baseline['beforeRevision'],
                             purpose=op['target']['purpose'], executed=facts['execution']['executed']))
        if report := os.environ.get('HARNESS_TEST_RECEIPT_AUDIT'):
            Path(report).write_text(json.dumps(dict(checks=rows, executions=9,
                transportReplays=1, originalFailurePreserved=True, freshEnvironment=True),
                indent=2) + '\n', encoding='utf8')


if __name__ == '__main__':
    unittest.main()
