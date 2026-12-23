"""Native capacity/resume seam: notes preserve observations, never certify output."""
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import context_manager as CM, context_view as V, working_context as WC
from loop.context_inspection import request_owner
from loop.provider import Msg, Reply
from tools.test_context_checkpoints import fixture_input_tokens
from tools.test_context_refresh import group
from tools import test_l0_contract_notes as notes


class NativeContractFlow(unittest.TestCase):
    def setUp(self):
        fixture = notes.ContractNotes()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        for key in ('session', 'core', 'r', 'reg'):
            setattr(self, key, getattr(fixture, key))
        self.session.run_id = 'a' * 32

    def test_recorded_observations_survive_native_summary_restart_and_amendment(self):
        from loop.provider import OpenAICompatProvider
        provider = OpenAICompatProvider(base_url='http://127.0.0.1:1/v1', api_key='fixture', model='fixture')
        provider.max_tokens = 256000
        provider.count_input_tokens = fixture_input_tokens
        self.session.request_context_limit = 131072
        contract = dict(input='public "outline" through Record.decode', expected='engine-map.json',
                        preserve='plain decoding keeps its original warning code', check='tests/test_decode.py')
        self.core.state['versions'] = {self.r['id']: 'observed-v1'}
        record = self.reg.get('record_working_summary').fn
        record(summary='Source confirms the public alias; the proposed broad rewrite was rejected.',
               sources=['records.py:18', 'action:source-read'], contracts=[contract])
        msgs = [Msg('system', 'Never expand the project permission.'),
                Msg('user', 'Keep my existing file changes and use the public alias.')]
        WC.append_updates(self.session, 'executor', msgs)
        original_note = next(m.content for m in msgs if m.content.startswith('[context-update:working-summary:'))
        for n in range(18):
            msgs += group(str(n), 'completed diagnostic detail ' * 160)
        msgs.append(Msg('user', 'Current correction: do not replace the alias with the generated file name.'))
        original = deepcopy([m.dump() for m in msgs])
        original_wire = deepcopy(provider._body(msgs, [])['messages'])
        summary = '\n'.join('## '+h+'\n- No claim of completed verification.' for h in (
            'User intent and corrections', 'Confirmed implementation decisions and reasons',
            'Public interfaces and compatibility constraints', 'Actual checks, failures and environment blockers',
            'Current work and next action'))
        pressure = dict(kind='api_context_limit', limit=131072, inputTokens=131073)
        with patch('loop.memory_runtime.prepare_body', side_effect=lambda s,r,b:b), \
                patch.object(provider, 'chat', return_value=Reply(summary)) as chat:
            with request_owner(self.session, 'executor'):
                actual = CM.prepare(provider, provider._body(msgs, []), limit_evidence=pressure)
        self.assertEqual(chat.call_count, 1)
        self.assertEqual([m.dump() for m in msgs], original)
        self.assertGreater(self.session.context_view_info['removedToolGroups'], 0)
        projected_note = next(m['content'] for m in actual['messages']
                              if '[model-context:checkpoint-state:working-summary]' in m.get('content',''))
        saved = json.loads(projected_note.split('[working-summary]\n', 1)[1])
        projected_message=next(m for m in actual['messages']
                               if '[model-context:checkpoint-state:working-summary]' in m.get('content',''))
        self.assertEqual(projected_message['role'],'assistant')
        self.assertNotIn('contracts',saved)
        for value in contract.values():self.assertIn(value,saved['summary'])
        text = json.dumps(actual, ensure_ascii=False)
        for value in (contract['expected'], 'records.py:18', 'observed-v1', 'Current correction:'):
            self.assertIn(value, text)
        # DSH history compaction may archive older messages. The deliberately
        # sparse summary stub above cannot certify that their text remains in
        # the live tail; require the exact original and its live archive link.
        view = json.loads(V.summary_path(self.session).read_text(encoding='utf8'))
        checkpoint = json.loads((self.session.dir / 'context-checkpoints' /
                                 ('cp-' + view['checkpointId'] + '.json')).read_text(encoding='utf8'))
        self.assertEqual(checkpoint['original']['messages'], original_wire)
        self.assertEqual(CM.fingerprint(checkpoint['original']), checkpoint['sourceVersion'])
        self.assertIn(checkpoint['id'], text)
        archived = json.dumps(checkpoint['original'], ensure_ascii=False)
        for value in ('actual business failure', 'Keep my existing file changes'):
            self.assertIn(value, archived)
        CM.validate_pairs(actual['messages'])

        fresh = SimpleNamespace(**vars(self.session))
        resumed = V.project(fresh, 'executor', provider._body(msgs, []))
        self.assertEqual(resumed['messages'], actual['messages'])
        self.session.task_input['revision'] = 2
        msgs.append(Msg('user', 'New request: outline must now resolve to current-map.json.'))
        before = [m.dump() for m in msgs]
        WC.append_updates(self.session, 'executor', msgs)
        self.assertEqual([m.dump() for m in msgs[:len(before)]], before)
        self.assertEqual(original_note, next(m.content for m in msgs if m.content.startswith('[context-update:working-summary:')))
        self.assertIn('未覆盖本轮新增要求', msgs[-1].content)
        self.assertEqual(self.core.read()['checks'], {})
        self.assertEqual(self.core.read()['pending'], [])
        length = len(msgs)
        WC.append_updates(self.session, 'executor', msgs)
        self.assertEqual(len(msgs), length, 'unchanged notes do not grow on every call')

        record(summary='Current caller confirms a different output under the new request.',
               sources=['caller.py:9'], contracts=[dict(input='outline', expected='current-map.json')])
        WC.append_updates(self.session, 'executor', msgs)
        self.assertIn('current-map.json', msgs[-1].content)
        self.assertIn('caller.py:9', msgs[-1].content)
        self.assertNotIn('旧观察', msgs[-1].content)
        final = V.project(self.session, 'executor', provider._body(msgs, []))
        self.assertTrue(any(m.get('content') == 'New request: outline must now resolve to current-map.json.'
                            for m in final['messages']))
        CM.validate_pairs(final['messages'])


if __name__ == '__main__': unittest.main(verbosity=2)
