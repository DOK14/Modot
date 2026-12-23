"""Native L0: exploration facts, delivery duties and model-only receipts."""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop.executor_core import ExecutorCore
from loop.provider import Msg
from loop import working_context as WC


class ExplorationSlimmingTests(unittest.TestCase):
    def setUp(self):
        self.saved={}
        self.core=ExecutorCore.__new__(ExecutorCore)
        self.core.session=SimpleNamespace(run_id='a'*32,dir=Path('fixture'),
            save=lambda **values:self.saved.update(values))
        self.core.task=dict(id='task',revision=1)
        self.core.state=dict(taskId='task',checks={},issues={},versions={})
        self.core.root=Path('fixture');self.core.stop=lambda:False
        self.core.save=lambda:None
        # This observation-only fake has no registered conversation or store.
        # Native background delivery is covered by test_async_checks/Electron.
        self.core._background_feedback=lambda messages:None
        p=patch('loop.projects.scope',return_value=dict(resources=[dict(id='code',kind='code',permission='read')]))
        p.start();self.addCleanup(p.stop)

    def observe(self,aid,purpose='exploration',status='failed',key=None):
        self.core.observe([dict(i=0,name='run_project_check',action_id=aid,
            args=dict(resource_id='code',script='assert value == 1',purpose=purpose))],
            {0:(dict(ok=status=='passed',projectRevisionAfter='v1',checkKey=key or aid,
                verification=dict(status=status,revision='v1'),
                process=dict(id='process-'+aid,argv=['python','.harness-check/input.py']),
                diagnostics=dict(counts={},keyErrors=[dict(text='AssertionError: actual result differs')],
                                 environmentBlockers=[])),0)})

    def finish(self,verify=None):
        self.core.finish('success',verify or dict(ok=True))
        return self.saved['executorCompletion']['completion']

    def test_failed_exploration_stays_a_fact_not_delivery_debt(self):
        self.observe('probe')
        self.assertEqual(self.core.read()['checks']['probe']['status'],'failed')
        self.assertEqual(self.core.read()['issues'],{})
        self.assertEqual(self.finish()['pending'],[])
        messages=[];self.core.feedback(messages)
        state=WC.fold_state_updates(m.content for m in messages)
        self.assertEqual(state['checks'],{})
        self.assertEqual(self.core.read()['checks']['probe']['purpose'],'exploration')
        self.assertEqual(self.core.read()['checks']['probe']['status'],'failed')

    def test_distinct_failed_probes_do_not_multiply_delivery_issues(self):
        for n in range(16):self.observe('probe-'+str(n))
        self.assertEqual(len(self.core.read()['checks']),16)
        self.assertEqual(self.finish()['pending'],[])

    def test_exploration_only_verification_is_not_a_generic_delivery_gap(self):
        self.observe('probe')
        completion=self.finish(dict(ok=True,codeChecks=dict(resources=[dict(resourceId='code',
            status='unverified',checks=[dict(purpose='exploration',status='failed')],pending=[])])))
        self.assertEqual(completion['pending'],[])
        self.assertNotIn('满足',completion['label'])

    def test_unknown_execution_is_still_visible_even_for_exploration(self):
        completion=self.finish(dict(ok=False,codeChecks=dict(resources=[dict(resourceId='code',
            status='unknown',checks=[dict(purpose='exploration',status='unknown')],pending=[])])))
        self.assertTrue(completion['pending'])

    def test_observation_does_not_replace_the_original_criterion(self):
        checks=dict(resources=[dict(resourceId='code',status='unverified',
            checks=[dict(purpose='exploration',status='failed')],pending=[])])
        observed=self.finish(dict(ok=False,verifierOk=True,codeChecks=checks))
        self.assertEqual(observed['pending'],[])
        actual=self.finish(dict(ok=False,verifierOk=False,reason='actual business assertion failed',codeChecks=checks))
        self.assertTrue(actual['pending'])
        self.assertIn('actual business',actual['pending'][0]['text'])

    def test_real_acceptance_failure_survives_normal_runtime_end(self):
        self.observe('test',purpose='acceptance')
        completion=self.finish()
        self.assertEqual(completion['status'],'completed')
        self.assertEqual(completion['pending'],[])
        self.assertNotIn('checkSummary',completion)
        self.assertNotIn('满足',completion['label'])

    def test_required_evidence_is_not_forgiven_by_exploration_label(self):
        self.observe('probe')
        completion=self.finish(dict(ok=False,acceptance=dict(ok=False,requirements=[
            dict(id='user-required',text='user-requested integration test',status='unverified')])))
        self.assertTrue(any(r['id']=='user-required' for r in completion['pending']))

    def test_agent_can_report_real_defect_found_by_exploration(self):
        self.observe('probe')
        with patch('loop.executor_core.C.context_resource'):
            result=self.core.troubleshoot('code','real API regression','incorrect return type',
                'reproduced using actual input','investigating',evidence_action_id='probe')
        self.assertTrue(self.finish()['pending'])
        messages=[];self.core.feedback(messages)
        state=WC.fold_state_updates(m.content for m in messages)
        issue=state['issues'][result['issue_id']]
        self.assertEqual(issue['origin'],'agent')
        self.assertIn('purpose',issue)

    def test_exploration_success_cannot_close_acceptance_failure(self):
        self.observe('test',purpose='acceptance',key='same')
        self.observe('probe',status='passed',key='same')
        self.assertNotIn('checkSummary',self.finish())
        self.assertEqual(self.core.read()['checks']['test']['status'],'failed')

    def legacy_issue(self):
        self.observe('old',purpose='acceptance')
        row=dict(issueId='legacy',resourceId='code',signature='检查未通过',state='investigating',
            attempts=[],latestActionId='old',checkKey='old',purpose='exploration')
        self.core.state['issues']['legacy']=row
        self.core.state['checks']['old']['purpose']='exploration'
        return row

    def test_legacy_auto_exploration_is_only_filtered_not_erased(self):
        row=self.legacy_issue();before=deepcopy(self.core.state)
        self.assertEqual(self.core.current_view()['issues'],{})
        self.assertEqual(self.finish()['pending'],[])
        self.assertEqual(self.core.state,before)
        self.assertIn(row['issueId'],self.core.read()['issues'])

    def test_legacy_unknown_or_manually_owned_issue_is_not_hidden(self):
        for kind in ['unknown','manual','agent']:
            with self.subTest(kind=kind):
                self.core.state=dict(taskId='task',checks={},issues={},versions={})
                row=self.legacy_issue()
                if kind=='unknown':self.core.state['checks'].clear()
                if kind=='manual':row['attempts']=[dict(hypothesis='real defect',result='confirmed')]
                if kind=='agent':row['origin']='agent'
                self.assertTrue(self.finish()['pending'])

    @staticmethod
    def receipt():
        return dict(ok=False,operationId='op',projectRevisionAfter='v1',checkKey='key',
            environment='environment',checkLabel='actual assertion',summary='actual check failed',
            process=dict(id='process',workspaceId='workspace',state='failed',exitCode=1,
                argv=['python','test.py'],pid=123,ownerPid=456,identity=dict(start='identity'),
                source=dict(threadId='thread',role='executor',logicalTaskId='task'),
                timingsMs=dict(profile=1,workspaceCopy=2),isolation=dict(profile='profile'),
                ownerIdentity=dict(start='owner'),started='time',finished='time'),
            executionEnvironment=dict(cwd='readonly-source',temporaryDirectory='writable-temp',
                writableDirectories=['writable-temp','.harness-check']),
            timingsMs=dict(lockWait=1),operationCosts=dict(gitProcesses=5),
            verification=dict(status='failed',revision='v1'),
            diagnostics=dict(counts=dict(failed=1),failedCases=[dict(text='test_actual_api',after=100)],
                firstFailure=dict(text='AssertionError: incorrect result',after=200,context=[dict(text='assert actual == expected')]),
                testReport=dict(state='failed',requirementAcceptance='not_inferred')))

    def test_model_projection_keeps_failure_and_readable_process_without_mutation(self):
        raw=self.receipt();before=deepcopy(raw)
        model=self.core.model_result('run_project_check',raw,dict(resource_id='code'))
        self.assertEqual(raw,before)
        self.assertFalse(model['ok'])
        diagnostics = deepcopy(before['diagnostics'])
        diagnostics['testReport'].pop('requirementAcceptance')
        self.assertEqual(model['diagnostics'], diagnostics)
        self.assertNotIn('verification', model)
        self.assertEqual(model['execution']['sourceRevision'], 'v1')
        self.assertEqual(model['process']['state'], 'failed')
        self.assertEqual(model['process']['exitCode'], 1)
        self.assertEqual(model['process']['id'],'process')
        self.assertEqual(model['executionEnvironment'],raw['executionEnvironment'])
        self.assertEqual(model['operationId'],'op')
        self.assertNotIn('timingsMs',model)
        self.assertNotIn('pid',model['process'])
        self.assertEqual(model['readOutput']['process_id'],'process')
        self.assertEqual(model['readOutput']['resource_id'],'code')

    def test_projection_cannot_hide_unknown_execution_or_human_wait(self):
        for raw in [dict(ok=False,execution_state='unknown',error='lost receipt'),
                    dict(ok=False,needs_human=True,question='permission decision'),
                    dict(ok=False,execution_state='cancelled_before_start')]:
            self.assertEqual(self.core.model_result('run_project_check',raw),raw)

    def test_successful_process_does_not_infer_acceptance_from_prints(self):
        raw=self.receipt();raw.update(ok=True,verification=dict(status='passed',revision='v1'))
        raw['process'].update(state='completed',exitCode=0)
        raw['diagnostics']['testReport']=dict(state='not_reported',requirementAcceptance='not_inferred')
        raw['diagnostics']['firstFailure']['text']='STEP FAILED: validate'
        model=self.core.model_result('run_project_check',raw)
        self.assertEqual(model['process']['exitCode'], 0)
        self.assertEqual(model['diagnostics']['firstFailure']['text'],'STEP FAILED: validate')
        self.assertEqual(model['diagnostics']['testReport'], dict(state='not_reported'))
        self.assertNotIn('verification', model)
        self.assertNotIn('assessment', model)
        self.assertEqual(raw['diagnostics']['testReport'],
                         dict(state='not_reported', requirementAcceptance='not_inferred'))

    def test_summary_ack_does_not_repeat_saved_content_or_drop_injection(self):
        raw=dict(ok=True,note='saved',summary='Keep public input alias',contracts=[dict(input='public',expected='mapped')],
                 role='executor',task='task',runId='run',scope='scope')
        model=self.core.model_result('record_working_summary',raw)
        self.assertTrue(model['ok']);self.assertNotIn('summary',model);self.assertNotIn('contracts',model)
        self.assertEqual(raw['contracts'][0]['input'],'public')

    def test_other_tools_keep_user_protection_and_source_pages(self):
        for name,raw in [('edit_project_file',dict(ok=False,code='revision_conflict',expected='old',current='new')),
                         ('inspect_code',dict(ok=True,text='COMPLETE SOURCE',revision='v2',nextLine=200))]:
            self.assertEqual(self.core.model_result(name,raw),raw)


if __name__=='__main__':unittest.main(verbosity=2)
