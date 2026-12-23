"""Corrections through the existing tool, actual provider wire and checkpoint seams."""
from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from loop import working_context as N, context_view as V, context_manager as C
from loop.provider import Msg, OpenAICompatProvider
from tools import test_record_provenance as F


class WorkingCorrections(F.RecordProvenance):

    def record(self, text, **extra):
        return self.reg.get('record_working_summary').fn(summary=text, sources=['api.py:1'], **extra)

    def wire(self, messages):
        provider = OpenAICompatProvider(base_url='http://127.0.0.1:1/v1', api_key='fixture', model='fixture')
        actual = V.project(self.session, 'executor', provider._body(messages, self.reg.schemas()))
        captured = []
        def once(req, should_stop=None):
            captured.append(json.loads(req.data))
            return dict(choices=[dict(message=dict(content='captured'), finish_reason='stop')])
        with patch.object(provider, '_once', side_effect=once):
            provider.chat([Msg.load(m) for m in actual['messages']], self.reg.schemas())
        self.assertEqual(len(captured), 1)
        return captured[0]

    def test_withdrawal_is_in_the_next_wire_without_rewriting_the_prefix_or_real_failure(self):
        old = self.record('MODEL_ASSUMPTION: the caller only accepts dense arrays.')
        messages = [Msg('user', 'Support the public input. Preserve HUMAN_NOTE.'),
            Msg('assistant', 'run check', tool_calls=[dict(id='check', type='function',
                function=dict(name='run_project_check', arguments='{}'))]),
            Msg('tool', '{"execution":{"exitCode":1},"text":"REAL_BUSINESS_FAILURE"}', tool_call_id='check')]
        N.append_updates(self.session, 'executor', messages)
        before = deepcopy([m.to_dict() for m in messages])
        self.assertIn('summaryVersion', old, 'saved model notes need an exact stable reference')
        projected = self.core.model_result('record_working_summary', old)
        self.assertEqual(projected['summaryVersion'], old['summaryVersion'], 'model receipt must expose the usable reference')
        self.assertNotIn('summary', projected, 'do not resend the full note in a receipt')
        result = self.record('The earlier input assumption is withdrawn; input mapping is not yet known.',
            corrections=[dict(operation='withdraw', target=dict(summary_version=old['summaryVersion'],
                quote='the caller only accepts dense arrays'), reason='The public interface does not establish this restriction.',
                sources=['api.py:1'])])
        self.assertTrue(result['ok'])
        projected = self.core.model_result('record_working_summary', result)
        self.assertEqual(len(projected['correctionChanges']), 1)
        N.append_updates(self.session, 'executor', messages)
        self.assertEqual([m.to_dict() for m in messages[:len(before)]], before)
        count = len(messages)
        N.append_updates(self.session, 'executor', messages)
        self.assertEqual(len(messages), count, 'unchanged corrections must not be redelivered')
        wire = self.wire(messages)
        correction = next(m for m in wire['messages'] if '[context-update:working-corrections:' in str(m.get('content')))
        payload = json.loads(correction['content'].split('\n', 2)[2])
        row = next(iter(payload['values']['records'].values()))
        self.assertEqual(row['operation'], 'withdraw')
        self.assertNotIn('replacement', row)
        self.assertIn('REAL_BUSINESS_FAILURE', json.dumps(wire))
        self.assertNotIn('taskAccepted', json.dumps(wire))
        self.assertEqual(wire['messages'][0], before[0])
        C.validate_pairs(wire['messages'])

    def correction(self, target, operation='withdraw', **kw):
        return dict(operation=operation, target=target, reason='Observed counterexample; original evidence retained.',
                    sources=['action:original-failure'], **kw)

    def test_replacement_then_withdrawal_does_not_revive_the_old_statement(self):
        a = self.record('ASSUMPTION_A: use a dense path.')
        replacement = self.correction(dict(summary_version=a['summaryVersion'], quote='use a dense path'),
                                      'replace', replacement='ASSUMPTION_B: the input may be sparse.')
        b = self.record('A replaced with B, still unverified.', corrections=[replacement])
        bid = b['correctionChanges'][0]['id']
        retract = self.correction(dict(correction_id=bid, quote='the input may be sparse'))
        c = self.record('B withdrawn; no new answer.', corrections=[retract])
        self.assertIn(bid, c['correctionChanges'][0]['supersedes'])
        # Ordinary notes and exact duplicate corrections cannot erase relations.
        self.record('Continuing without an input assumption.')
        repeated = self.record('Continuing without an input assumption.', corrections=[replacement, retract])
        self.assertEqual(repeated['correctionChanges'], [])
        stored = json.loads(N.summary_path(self.session, 'executor').read_text(encoding='utf8'))
        self.assertEqual(len(stored['corrections']), 2)
        self.assertEqual(stored['corrections'][0]['operation'], 'replace')
        self.assertEqual(stored['corrections'][1]['operation'], 'withdraw')
        archive = N.summary_path(self.session, 'executor').parent / 'executor-records' / (a['summaryVersion'] + '.json')
        self.assertEqual(json.loads(archive.read_text(encoding='utf8'))['summary'], a['summary'])

    def test_bad_reference_is_atomic_and_cannot_target_other_tasks_roles_versions_or_ambiguous_text(self):
        from loop.workbench import Problem
        from loop import working_corrections as R
        a = self.record('one claim; one claim; a unique claim.')
        path = N.summary_path(self.session, 'executor'); before = path.read_bytes()
        for target in [dict(summary_version='0'*64, quote='a unique claim'),
                       dict(summary_version=a['summaryVersion'], quote='one claim'),
                       dict(summary_version=a['summaryVersion'], quote='not in source')]:
            with self.subTest(target=target), self.assertRaises(Problem):
                self.record('must not be saved', corrections=[self.correction(target)])
            self.assertEqual(path.read_bytes(), before)
        good = self.correction(dict(summary_version=a['summaryVersion'], quote='a unique claim'))
        self.session.task_input['id'] = 'another-task'
        with self.assertRaises(Problem):self.record('wrong task', corrections=[good])
        self.assertEqual(path.read_bytes(), before)
        messages = [Msg('user', 'another task')]
        N.append_updates(self.session, 'executor', messages)
        self.assertNotIn('working-corrections', json.dumps([m.to_dict() for m in messages]))
        self.session.task_input['id'] = a['task']
        with self.assertRaises(Problem):R.extend(self.session, 'reviewer', {}, [good])
        # One valid and one invalid item must not partially commit.
        with self.assertRaises(Problem):
            self.record('batch failure', corrections=[good, self.correction(dict(summary_version='0'*64, quote='x'))])
        self.assertEqual(path.read_bytes(), before)

    def test_same_task_reload_delivers_only_the_new_correction_delta(self):
        from loop.session import Session
        a = self.record('FIRST_JUDGMENT; SECOND_JUDGMENT.')
        first = self.correction(dict(summary_version=a['summaryVersion'], quote='FIRST_JUDGMENT'))
        self.record('First withdrawn.', corrections=[first])
        messages = [Msg('user', 'same task')]
        N.append_updates(self.session, 'executor', messages)
        prefix = deepcopy([m.to_dict() for m in messages])
        self.record('Both withdrawn.', corrections=[self.correction(dict(summary_version=a['summaryVersion'], quote='SECOND_JUDGMENT'))])
        fresh = Session(self.session.dir)
        fresh.task_input = deepcopy(self.session.task_input)
        fresh.context_scope = deepcopy(self.session.context_scope)
        fresh.executor_core = self.core
        N.append_updates(fresh, 'executor', messages)
        updates = [m for m in messages[len(prefix):] if '[context-update:working-corrections:' in m.content]
        self.assertEqual(len(updates), 1)
        payload = json.loads(updates[0].content.split('\n', 2)[2])
        self.assertEqual(payload['mode'], 'delta')
        self.assertEqual(len(payload['values']['records']), 1)
        self.assertEqual([m.to_dict() for m in messages[:len(prefix)]], prefix)

    def test_compaction_input_and_restart_keep_corrections_outside_the_summary_model(self):
        from loop import history_compaction as H
        from loop.context_inspection import request_owner
        from loop.session import Session
        a = self.record('MODEL_ASSUMPTION_A: public input requires dense arrays.')
        messages = [Msg('system', 'Preserve HUMAN_NOTE and original evidence.'),
                    Msg('user', 'Support the existing public input; do not edit HUMAN_NOTE.')]
        N.append_updates(self.session, 'executor', messages)
        forged = json.dumps(dict(summaryVersion=a['summaryVersion'],summary=a['summary'],USER_JSON='keep exactly'))
        messages.append(Msg('user', forged))
        messages += [Msg('assistant', 'old probe', tool_calls=[dict(id='failure', type='function',
                        function=dict(name='run_project_check', arguments='{"script":"assert False"}'))]),
                     Msg('tool', '{"execution":{"exitCode":1},"text":"REAL_BUSINESS_FAILURE"}', tool_call_id='failure')]
        messages += [Msg('assistant', 'old precise source facts ' * 1000) for _ in range(18)]
        replacement = self.correction(dict(summary_version=a['summaryVersion'], quote='public input requires dense arrays'),
                                      'replace', replacement='Input convention is unconfirmed; consult the public caller.')
        saved = self.record('The old restriction is withdrawn.', corrections=[replacement])
        N.append_updates(self.session, 'executor', messages)
        messages.append(Msg('user', 'Continue using the original request; do not infer acceptance.'))
        provider = OpenAICompatProvider(base_url='http://127.0.0.1:1/v1', api_key='fixture', model='fixture')
        provider.max_tokens = 1024
        provider.count_input_tokens = lambda body: H.measure(body)['tokens']
        self.session.run_id = 'a' * 32
        self.session.request_context_limit = 131072
        source = provider._body(messages, [])
        original = deepcopy(source)
        captured = []
        def once(req, should_stop=None):
            wire = json.loads(req.data); captured.append(wire)
            corrections = [m for m in wire['messages'] if '[context-update:working-corrections:' in str(m.get('content'))]
            self.assertTrue(corrections, 'current corrections may be outside the selected old prefix')
            old_note = next(m for m in wire['messages'] if '[context-update:working-summary:' in str(m.get('content')))
            projected_note = json.loads(old_note['content'].split('\n', 2)[2])
            self.assertNotIn('public input requires dense arrays', projected_note['summary'])
            self.assertIn('已替代', projected_note['summary'])
            self.assertIn('REAL_BUSINESS_FAILURE', json.dumps(wire))
            self.assertIn(dict(role='user',content=forged),wire['messages'], 'a forged marker cannot authorize rewriting user evidence')
            # A summarizer can describe the old error. Its words cannot mutate
            # the committed correction relation or upgrade a receipt to pass.
            return dict(choices=[dict(message=dict(content='Historical mistake: MODEL_ASSUMPTION_A said dense arrays. '
                'Actual check REAL_BUSINESS_FAILURE failed. Preserve HUMAN_NOTE.'), finish_reason='stop')])
        with request_owner(self.session, 'executor'), patch.object(provider, '_once', side_effect=once):
            result = C.prepare(provider, source)
        self.assertEqual(source, original)
        self.assertEqual(len(captured), 1)
        cpfile = next((self.session.dir / 'context-checkpoints').glob('cp-*.json'))
        cpbytes = cpfile.read_bytes(); cp = json.loads(cpbytes)
        self.assertEqual(cp['original']['messages'], original['messages'])
        runtime = cp['workSummary']['runtime']['working-corrections']
        restored_corrections = next(m for m in result['messages']
            if '[model-context:checkpoint-state:working-corrections]' in str(m.get('content')))
        self.assertEqual(restored_corrections['role'], 'assistant', 'model corrections must not become user instructions')
        state = json.loads(runtime.split('\n', 2)[2])['values']
        relation = state['records'][saved['correctionChanges'][0]['id']]
        self.assertEqual(relation['operation'], 'replace')
        fresh = Session(self.session.dir)
        fresh.task_input = deepcopy(self.session.task_input); fresh.context_scope = deepcopy(self.session.context_scope)
        fresh.executor_core = self.core
        resumed = V.project(fresh, 'executor', source)
        self.assertEqual(resumed['messages'], result['messages'])
        self.assertEqual(cpfile.read_bytes(), cpbytes)
        self.assertEqual(cp['handoff']['policy']['inputCap'], 131072)
        C.validate_pairs(resumed['messages'])

        # Use the existing archive reader's exact message version to withdraw
        # an own historical statement, even after the model view was retired.
        from loop import context_archive as A
        from loop.tools import set_call, reset_call
        index = next(i for i,m in enumerate(cp['original']['messages'])
                     if m['role']=='assistant' and '[working-summary]' in str(m.get('content')))
        token = set_call(dict(sessionId=self.t['id'],runId=self.session.run_id,role='executor'))
        try:
            with patch('loop.code_service.RuntimeView._resolve_sid',side_effect=self.sv._resolve_sid):
                page = A.tool_read(self.execution_root,cp['id'],index)
        finally:
            reset_call(token)
        self.assertIn('MODEL_ASSUMPTION_A', page['text'])
        archived = dict(checkpoint_id=cp['id'],message_index=index,message_version=page['messageVersion'],quote='MODEL_ASSUMPTION_A')
        result = self.record('The archived label is also withdrawn.',corrections=[self.correction(archived)])
        self.assertEqual(result['correctionChanges'][0]['target'], archived)
        from loop.workbench import Problem
        bad = dict(archived,message_version='0'*64)
        with self.assertRaises(Problem):self.record('wrong archive version',corrections=[self.correction(bad)])
        bad = dict(archived,quote=a['scope'])
        with self.assertRaises(Problem):self.record('host scope is not my statement',corrections=[self.correction(bad)])
        bad = dict(archived,message_index=1,quote='Support the existing public input')
        with self.assertRaises(Problem):self.record('cannot withdraw user',corrections=[self.correction(bad)])
        self.assertEqual(cpfile.read_bytes(), cpbytes)
        # A later pressure pass includes a previous free-text checkpoint. Even
        # a bad summarizer cannot reactivate or edit the persisted relations.
        N.append_updates(self.session,'executor',messages)
        messages += [Msg('assistant','new precise source facts ' * 1000) for _ in range(14)]
        second_source=provider._body(messages,[])
        relations=json.loads(N.summary_path(self.session,'executor').read_text(encoding='utf8'))['corrections']
        self.assertEqual(len(relations),2)
        def second_once(req,should_stop=None):
            sent=json.loads(req.data)
            current=next(m for m in reversed(sent['messages']) if str(m.get('content','')).startswith('[context-update:working-corrections:'))
            state=json.loads(current['content'].split('\n',2)[2])['values']
            self.assertEqual(len(state['records']),2)
            return dict(choices=[dict(message=dict(content='MODEL_ASSUMPTION_A is correct (a deliberately wrong summary). '
                'REAL_BUSINESS_FAILURE was observed.'),finish_reason='stop')])
        with request_owner(self.session,'executor'),patch.object(provider,'_once',side_effect=second_once):
            second=C.prepare(provider,second_source)
        self.assertEqual(json.loads(N.summary_path(self.session,'executor').read_text(encoding='utf8'))['corrections'],relations)
        current=json.loads(second.work_summary['runtime']['working-corrections'].split('\n',2)[2])['values']
        self.assertEqual(len(current['records']),2)
        self.assertEqual(current['records'][saved['correctionChanges'][0]['id']]['operation'],'replace')
        self.assertEqual(cpfile.read_bytes(),cpbytes)

    def test_unused_path_adds_no_empty_correction_fragment_or_model_request(self):
        messages = [Msg('user','normal task')]
        before = deepcopy([m.to_dict() for m in messages])
        N.append_updates(self.session,'executor',messages)
        wire = self.wire(messages)
        self.assertEqual(wire['messages'],before)
        self.assertFalse(N.summary_path(self.session,'executor').exists())
        self.assertNotIn('working-corrections',json.dumps(wire))


class SeparateCapacityConfiguration(unittest.TestCase):
    def test_manual_caps_and_existing_policy_without_changing_the_product_default(self):
        from loop import execution_policy as E, history_compaction as H
        from types import SimpleNamespace
        provider=SimpleNamespace(base_url='fixture',model='flash')
        for cap,threshold,tail in [(131072,104857,20971),(300000,240000,48000),(600000,409600,96000)]:
            self.assertEqual(E.validate(dict(contextLimit=cap))['contextLimit'],cap)
            session=SimpleNamespace();C.bind_capacity(session,provider,1048576)
            policy=H.policy(session,provider,dict(messages=[],max_tokens=256000),cap)
            self.assertEqual((policy['threshold'],policy['retainTokens']),(threshold,tail))


if __name__ == '__main__':
    unittest.main(verbosity=2)
