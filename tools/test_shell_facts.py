"""Factual command/context regressions; controlled replies, no external models."""
import json
import unittest
from copy import deepcopy
from unittest.mock import patch
from unittest.mock import Mock

from loop import context_view as V, executor_core as EC
from loop.loop import run
from loop.tools import Registry
from loop.provider import Msg
from loop import workbench as W
from tools.test_conversations import ConversationFixture
from tools import test_context_modes as modes


class FactSemanticsTests(ConversationFixture, unittest.TestCase):
    owner = modes.ContextModeTests.owner

    def core(self):
        _, root, session, provider, _ = self.owner('l0', calls=0)
        session.task_input = dict(id='shell-facts', revision=1, kind='new')
        return EC.ExecutorCore(session, root), session, provider

    def test_normal_finish_does_not_invent_an_assistant_verdict(self):
        core, session, provider = self.core()
        summary = dict(status='incomplete', resources=[dict(resourceId='code',
            status='failed', checks=[dict(status='failed', purpose='exploration')], pending=[])])
        final = 'Observed IMPORT_FAILURE. I have not verified this path.'
        reply = dict(choices=[dict(message=dict(content=final), finish_reason='stop')])
        with patch.object(provider, '_once', return_value=reply), \
                patch('loop.code_service.executor_verification', return_value=summary):
            result = run('Inspect this project', provider, Registry(), lambda: dict(ok=True),
                session=session, executor_only=True, execution_core=core, max_turns=2)
        self.assertEqual(result['status'], 'success')
        self.assertEqual(session.load()['final'], final)
        self.assertEqual(result['verify']['codeChecks'], summary)

    def test_default_context_is_not_a_ranked_check_queue(self):
        core, session, _ = self.core()
        rid='code'
        core.state['versions'][rid]='docs-v2'
        for i in range(12):
            core.state['checks'][str(i)]=dict(resourceId=rid, revision='code-v1',
                status='failed', actionId=str(i), checkKey=str(i))
        with patch.object(core, 'read', return_value=dict(ok=True, taskId='shell-facts',
                demandRevision=1, checks=deepcopy(core.state['checks']), versions={rid:'docs-v2'},
                issues={}, pending=[])):
            messages=[]
            core.feedback(messages)
            payload=json.loads(messages[-1].content.split('\n',2)[2])['values']
            self.assertEqual(payload.get('checks',{}), {})
            self.assertEqual(payload['versions'],{rid:'docs-v2'})
            self.assertNotIn('checkSummary',core.completion('success',{}))
            self.assertEqual(len(core.read()['checks']),12)

    def test_summary_requests_observations_without_completion_judgement(self):
        instruction = V.SUMMARY_INSTRUCTION
        self.assertIn('Do not decide whether the task is complete', instruction)
        self.assertIn('Attribute requirements to actual user messages', instruction)
        self.assertIn('not implementation choices or self-checks', instruction)

    def test_only_trusted_old_state_is_retired_from_model_projection(self):
        from loop.context_manager import RequestBody
        from loop.working_context import state_snapshot_content
        core, session, _ = self.core()
        content=state_snapshot_content('executor-work',dict(taskId='shell-facts',
            checks={'bad':dict(status='failed',revision='v1')},versions={'code':'v2'}))
        body=RequestBody(dict(messages=[dict(role='system',content='preserve edits'),
            dict(role='user',content=content),dict(role='user',content=content)]),
            {2:(('runtimeUpdate',content),)})
        original=deepcopy(body)
        with patch('loop.workspace_instructions.load',return_value=''):
            projected=V.project(session,'executor',body,work_summary={})
        self.assertEqual(body,original)
        self.assertEqual(projected['messages'][1]['content'],content)
        self.assertNotIn('bad',projected['messages'][2]['content'])
        self.assertIn('v2',projected['messages'][2]['content'])


class CommandOutputTests(ConversationFixture, unittest.TestCase):
    def test_record_failure_kills_process_and_closes_both_streams(self):
        from loop import safe_executor,permissions
        process=Mock(pid=1234,workspace_lease=None,execution_environment=None)
        with patch.object(W,'current_revision',return_value='v1'), \
                patch.object(W.RT,'identity',return_value='identity'), \
                patch.object(permissions,'profile',return_value={'revision':1}), \
                patch.object(permissions,'effective_sandbox',return_value='workspace-write'), \
                patch.object(safe_executor,'start',return_value=process), \
                patch.object(W,'atomic_json',side_effect=OSError('fixture disk unavailable')):
            with self.assertRaises(OSError):
                W.launch(dict(id='workspace',path=str(self.root)),['python','-c','print(1)'],
                    force_isolated=True,separate_output=True)
        process.kill.assert_called_once()
        process.stdout.close.assert_called_once()
        process.stderr.close.assert_called_once()

    def test_new_streams_and_old_combined_output_are_not_confused(self):
        from loop.filelock import atomic_json
        ident='f'*32
        W.record_path(ident).parent.mkdir(parents=True,exist_ok=True)
        atomic_json(W.record_path(ident),dict(id=ident,state='completed',exitCode=0,outputFormat='separate'))
        W.append_output(ident,'stdout 中文\n',stream='stdout')
        W.append_output(ident,'stderr 真失败\n',stream='stderr')
        self.assertEqual(W.process_output(ident,stream='stdout')['text'],'stdout 中文\n')
        self.assertEqual(W.process_output(ident,stream='stderr')['text'],'stderr 真失败\n')
        self.assertIn('真失败',W.process_output(ident)['text'])
        atomic_json(W.record_path(ident),dict(id=ident,state='completed',exitCode=1))
        self.assertEqual(W.process_output(ident)['process']['outputFormat'],'combined')
        with self.assertRaises(W.Problem):W.process_output(ident,stream='stderr')
        for bad in ([],{},1):
            with self.subTest(stream=bad),self.assertRaises(W.Problem):
                W.process_output(ident,stream=bad)

    def test_output_bound_is_shared_and_reports_truncation(self):
        from loop.filelock import atomic_json
        ident='e'*32
        W.record_path(ident).parent.mkdir(parents=True,exist_ok=True)
        atomic_json(W.record_path(ident),dict(id=ident,state='completed',exitCode=1,outputFormat='separate'))
        with patch.object(W,'MAX_PROCESS_OUTPUT',8):
            W.append_output(ident,'123456',stream='stdout')
            W.append_output(ident,'abcdef',stream='stderr')
        self.assertEqual(W.process_output(ident)['text'],'123456ab')
        self.assertTrue(W.process_output(ident)['truncated'])
        self.assertEqual(W.process_output(ident,stream='stderr')['text'],'ab')


if __name__=='__main__':unittest.main(verbosity=2)
