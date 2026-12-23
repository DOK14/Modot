"""Model notes remain observations through recording, continuation and projection."""
from copy import deepcopy
import json
import unittest

from loop import context_view as V, working_context as N
from loop.executor_core import ExecutorCore
from loop.provider import Msg
from loop.tools import default_registry
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as fixtures


class RecordProvenance(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.setup_code()
        self.session.task_input = dict(id='record-provenance', revision=1)
        self.session.context_scope = dict(resource=self.r['id'])
        self.session.effective_requirements = dict(taskId='record-provenance', revision=1,
            entries=[dict(kind='goal', text='Configure a code; preserve defaults.')])
        self.core = ExecutorCore(self.session, self.execution_root)
        self.reg = default_registry(self.execution_root)
        self.core.install(self.reg)

    def record_legacy(self):
        return self.reg.get('record_working_summary').fn(
            summary='I chose a deprecation warning and my own test passed.',
            sources=['action:my-self-test'], contracts=[dict(input='custom subclass attribute',
                expected='MUST_WARN_NEXT_RELEASE', preserve='my invented compatibility policy',
                check='test_I_just_added')])

    def test_self_test_and_choice_are_not_user_messages_or_requirements(self):
        self.core.state['checks']['real-failure'] = dict(status='failed', revision='v1')
        before = deepcopy(self.core.state)
        demands = deepcopy(self.core.requirements())
        self.record_legacy()
        user = Msg('user', 'Configure a code; preserve defaults.')
        messages = [user]
        N.append_updates(self.session, 'executor', messages)
        note = messages[-1]
        self.assertEqual(note.role, 'assistant')
        self.assertEqual([m.content for m in messages if m.role == 'user'], [user.content])
        self.assertEqual(self.core.requirements(), demands)
        self.assertEqual(self.core.state, before)
        view = json.loads(note.content.split('\n', 2)[2])
        self.assertNotIn('contracts', view)
        self.assertIn('MUST_WARN_NEXT_RELEASE', view['summary'])

    def test_new_tool_keeps_summary_and_sources_required_with_optional_corrections(self):
        tool = self.reg.get('record_working_summary')
        self.assertEqual(set(tool.parameters['required']), {'summary', 'sources'})
        self.assertEqual(set(tool.parameters['properties']), {'summary', 'sources', 'corrections'})
        self.assertNotIn('contracts', self.core.instruction())
        self.assertTrue(tool.fn(summary='Alias overview produces cards.json; observed in api.py.',
                                sources=['api.py:1'])['ok'])

    def test_legacy_mapping_keeps_disk_scope_basis_and_no_duplicate_updates(self):
        row = self.record_legacy()
        path = N.summary_path(self.session, 'executor')
        original = path.read_bytes()
        self.session.task_input['revision'] = 2
        messages = [Msg('user', 'New request: change the implementation choice.')]
        N.append_updates(self.session, 'executor', messages)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(messages[-1].role, 'assistant')
        view = json.loads(messages[-1].content.split('\n', 2)[2])
        self.assertEqual(view['contractBasis'], row['contractBasis'])
        self.assertIn('第1轮', view['contractContext'])
        self.assertIn('第2轮', view['contractContext'])
        for value in row['contracts'][0].values():
            self.assertIn(value, view['summary'])
        count = len(messages)
        N.append_updates(self.session, 'executor', messages)
        self.assertEqual(len(messages), count)

    def test_checkpoint_projects_work_as_assistant_and_keeps_user_and_failure(self):
        from loop.context_manager import RequestBody, validate_pairs, content_spans
        row = self.record_legacy()
        legacy = '[context-update:working-summary:old]\n[working-summary]\n' + json.dumps(row)
        source = RequestBody(dict(messages=[dict(role='system', content='Preserve user edits.'),
            dict(role='user', content='Configure a code; preserve defaults.'),
            dict(role='user', content='[working-summary] literal USER_TEXT must stay user.')]), {})
        original = deepcopy(source)
        saved = dict(sourceCount=2, text='I selected a warning; this was not requested.', runtime={
            'working-summary': legacy,
            'executor-work': 'REAL_FAILURE: version v1; check failed; no acceptance inferred.'})
        actual = V.project(self.session, 'executor', source, work_summary=saved)
        own = [m for m in actual['messages'] if '[model-context:work-checkpoint]' in m.get('content','')
               or '[model-context:checkpoint-state:working-summary]' in m.get('content','')]
        self.assertEqual(len(own), 2)
        self.assertTrue(all(m['role'] == 'assistant' for m in own))
        for index, message in enumerate(actual['messages']):
            if '[model-context:checkpoint-state:working-summary]' in message.get('content',''):
                self.assertTrue(any(kind == 'runtimeUpdate' for kind, _, _ in
                                    content_spans(message['content'], actual.parts[index])))
        self.assertEqual(source, original)
        self.assertIn(source['messages'][1], actual['messages'])
        self.assertIn(source['messages'][2], actual['messages'])
        note = json.loads(own[1]['content'].split('[working-summary]\n', 1)[1])
        self.assertNotIn('contracts', note)
        self.assertIn('MUST_WARN_NEXT_RELEASE', note['summary'])
        self.assertIn('REAL_FAILURE', json.dumps(actual))
        validate_pairs(actual['messages'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
