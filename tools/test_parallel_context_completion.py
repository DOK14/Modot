"""Native execution with stable history and runtime/acceptance separation."""
import json
import unittest
from unittest.mock import patch

from loop import execution_completion as EC, working_context as WC
from loop import context_manager as CM
from loop.loop import run
from loop.provider import Msg, ProviderError
from loop.executor_core import ExecutorCore
from loop.tools import Registry
from tools.test_conversations import ConversationFixture
from tools import test_context_modes as modes


class ParallelCompletionTests(ConversationFixture, unittest.TestCase):
    owner = modes.ContextModeTests.owner

    def setup_loop(self):
        _, root, session, provider, _ = self.owner('l0', calls=0)
        session.task_input = dict(id='task', revision=1, kind='new')
        return root, session, provider, ExecutorCore(session, root)

    def execute(self, session, provider, core, verify=lambda: {'ok': True}, **kwargs):
        return run('Implement within scope', provider, Registry(), verify,
            session=session, system='Stable policy', execution_core=core,
            executor_only=True, max_turns=8, **kwargs)

    @staticmethod
    def response(text='Done, with verification limits reported.', finish='stop'):
        return dict(choices=[dict(message=dict(role='assistant', content=text), finish_reason=finish)])

    def test_normal_reply_needs_no_review_or_pass(self):
        _, session, provider, core = self.setup_loop()
        with patch.object(provider, '_once', return_value=self.response()) as request:
            result = self.execute(session, provider, core, verify=lambda: {'ok': False, 'reason': 'actual check failed'})
        self.assertEqual(request.call_count, 1)
        self.assertEqual(result['status'], 'success', result.get('why'))
        self.assertFalse(result['verify']['ok'])
        completion = session.load()['executorCompletion']['completion']
        self.assertEqual(completion['status'], 'completed')
        self.assertTrue(completion['pending'])

    def test_output_truncation_upstream_failure_and_user_stop_stay_distinct(self):
        for mode, expected in [('truncated', 'budget'), ('partial_tool', 'budget'), ('provider', 'error'), ('stop', 'paused')]:
            with self.subTest(mode=mode):
                _, session, provider, owner = self.setup_loop()
                stopped = [False]
                def once(request, should_stop=None):
                    if mode == 'provider':
                        raise ProviderError('provider balance unavailable', kind='balance', status=402)
                    if mode == 'stop': stopped[0] = True
                    if mode == 'partial_tool':
                        return dict(choices=[dict(message=dict(content='Partial tool request', tool_calls=[
                            dict(id='bad',type='function',function=dict(name='not_executed',arguments='{}'))]), finish_reason='length')])
                    return self.response('Partial response', 'length' if mode == 'truncated' else 'stop')
                with patch.object(provider, '_once', side_effect=once):
                    result = self.execute(session, provider, owner, should_stop=lambda: stopped[0])
                self.assertEqual(result['status'], expected, result.get('why'))
                completion = session.load()['executorCompletion']['completion']
                self.assertNotEqual(completion['status'], 'running')
                self.assertNotEqual(completion['status'], 'completed')

    def test_runtime_updates_remain_in_canonical_history(self):
        _, session, provider, owner = self.setup_loop()
        with patch('loop.project_activity.model_notice', return_value='Persistent project progress'), \
                patch.object(provider, '_once', return_value=self.response()):
            result = self.execute(session, provider, owner)
        self.assertEqual(result['status'], 'success')
        self.assertIn('Persistent project progress', str(session.load()['msgs']))


class ParallelContextTests(unittest.TestCase):
    def test_runtime_end_keeps_explicit_remaining_work_visible(self):
        state = dict(nativeExecutor=True, state='success', executorAcceptance=dict(requirements=[
            dict(id='compat', text='Compatibility branch still needs implementation', status='unverified')]))
        result = EC.overview(state)
        self.assertEqual(result['status'], 'completed')
        self.assertTrue(any('Compatibility branch' in p['text'] for p in result['pending']))

    def test_background_checks_and_compression_preserve_real_user(self):
        messages = [Msg('system', 'Stable policy'), Msg('user', 'Real user instruction must remain.')]
        for i in range(80):
            before = [m.dump() for m in messages]
            WC.append_state_update(messages, 'background-checks', dict(taskId='task', checks=[dict(revision=i, stage='x' * 3500)]))
            self.assertEqual(before, [m.dump() for m in messages[:-1]])
        body = CM.RequestBody({'messages': [m.to_dict() for m in messages]},
            {i: m.context_parts for i, m in enumerate(messages) if m.context_parts})
        compacted, _ = CM.candidate(body, 1, 'checkpoint')
        self.assertLess(len(json.dumps(compacted)), len(json.dumps(body)) // 4)
        self.assertIn(messages[1].to_dict(), compacted['messages'])


if __name__ == '__main__':
    unittest.main()
