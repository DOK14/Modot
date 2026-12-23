"""Historical unfinished reviews must not block a native L0 run."""
import os
import unittest
from unittest.mock import patch

from loop import workbench as W
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


class DirectRepairTests(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.code = self.setup_code()
        W.git(self.ws, ['switch', '-c', 'agent/direct-repair'])
        self.session.run_id = W.RT.register(self.session.dir, os.getpid())['run_id']
        self.session.task_input = dict(id='lean-task', revision=1)
        self.session.save(taskInput=self.session.task_input, run_id=self.session.run_id)

    def test_native_l0_finishes_with_an_old_review_still_pending(self):
        from loop import execution_policy
        from loop.native_entry import NativeEntry
        from loop.provider import MockProvider
        from loop.tools import default_registry

        revision = W.current_revision(self.ws)
        review = self.session.dir / 'role-runs' / (self.session.run_id + '.json')
        W.atomic_json(review, dict(runId=self.session.run_id, dirty={self.r['id']: revision},
            candidates=dict(pending=dict(resourceId=self.r['id'], revision=revision, state='running')),
            executionDeclaration=dict(status='in_progress', remaining=['Waiting for reviewer'],
                revisions={self.r['id']: revision}, taskBinding=dict(logicalTaskId='lean-task', demandRevision=1))))
        old_review = review.read_bytes()

        self.session.task_input = dict(self.session.task_input, kind='new')
        execution_policy.begin(self.session, execution_policy.defaults(), self.execution_root, entry='native_l0')
        entry = NativeEntry(self.session, self.execution_root, lambda: False)
        registry = default_registry(self.execution_root)
        goal = 'Fix addition'
        final = 'Implementation finished. The check is still outstanding.'
        provider = MockProvider([dict(text=final)])
        try:
            system, fragments, _, _ = entry.prepare(
                registry, 'Validate the current work', 'Validate the current work',
                self.session.task_input, [], goal, [('task', goal)], None)
            self.assertIsNone(registry.get('authorize_reviewer_repair'))
            with patch.object(provider, 'chat', wraps=provider.chat) as requests, \
                    patch('loop.code_service.executor_verification', return_value=None):
                result = entry.run(goal, execution_policy.provider(provider, self.session, 'executor'),
                    registry, lambda: dict(ok=False, reason='The assertion is still failing.'),
                    system=system, system_fragments=fragments, session=self.session, max_turns=8)
        finally:
            entry.close()
        self.assertEqual(result['status'], 'success', result)
        self.assertEqual(result['final'], final)
        self.assertFalse(result['verify']['ok'])
        self.assertEqual(result['verify']['reason'], 'The assertion is still failing.')
        requests.assert_called_once()
        state = self.session.load()
        self.assertEqual((state['status'], state['final']), ('success', final))
        self.assertFalse(any(row['act'] == 'assistant_wait' for row in self.session.events()))
        self.assertEqual(review.read_bytes(), old_review)


if __name__ == '__main__':
    unittest.main()
