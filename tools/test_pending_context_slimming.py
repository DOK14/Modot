"""Native pending projection, replacement and independent output/config boundaries."""
from copy import deepcopy
import unittest
from unittest.mock import patch
from loop import execution_policy as E
from loop import execution_completion as EC, workbench as W
from tools import test_l0_exploration_slimming as fixture


class PendingContextTests(unittest.TestCase):
    setUp = fixture.ExplorationSlimmingTests.setUp
    observe = fixture.ExplorationSlimmingTests.observe
    finish = fixture.ExplorationSlimmingTests.finish

    def test_failed_action_is_one_receipt_not_a_new_duty(self):
        self.observe('failure',purpose='acceptance')
        result=self.finish(dict(ok=False,verifierOk=True,codeChecks=dict(resources=[dict(
            resourceId='code',status='failed',pending=[dict(operationId='op',actionId='failure',status='failed',text='actual failure')],
            checks=[dict(operationId='op',actionId='failure',status='failed')])])))
        self.assertEqual(result['pending'],[],result)
        self.assertNotIn('checkSummary',result)
        self.assertEqual(self.core.read()['checks']['failure']['status'],'failed')

    def test_old_success_is_history_not_new_required_work(self):
        self.observe('pass',purpose='acceptance',status='passed')
        self.core.state['versions']['code']='v2'
        self.assertEqual(self.core.read()['pending'],[])
        self.assertEqual(self.finish()['pending'],[])
        self.assertEqual(self.core.read()['checks']['pass']['revision'],'v1')

    def test_distinct_failures_remain_records_without_new_duties(self):
        self.observe('first',purpose='acceptance')
        self.observe('second',purpose='acceptance')
        self.assertEqual(self.finish()['pending'],[])
        self.assertNotIn('checkSummary',self.finish())

    def test_old_failure_stays_visible_without_repeated_history_debt(self):
        self.observe('failure',purpose='acceptance')
        self.core.state['versions']['code']='v2'
        result=self.finish()
        self.assertEqual(result['pending'],[],result)
        self.assertNotIn('checkSummary',result)
        self.assertEqual(self.core.read()['checks']['failure']['status'],'failed')
        self.assertEqual(self.core.read()['pending'],[],'the open issue already carries this failure')

    def test_unknown_execution_and_required_obligations_survive_dedup(self):
        result=self.finish(dict(ok=False,verifierOk=True,codeChecks=dict(resources=[dict(
            resourceId='code',status='unknown',checks=[],pending=[])]),
            acceptance=dict(ok=False,requirements=[dict(id='explicit',status='unverified',text='Required real test')])) )
        self.assertEqual(len(result['pending']),2)

    def test_superseded_entry_stays_historical_after_later_edit(self):
        self.observe('bad',purpose='acceptance')
        self.core.state['checks']['bad']['entryReplacement']=dict(actionId='new',revision='v1')
        self.core.state['versions']['code']='v2'
        result=self.finish(dict(ok=True,codeChecks=dict(resources=[dict(resourceId='code',status='incomplete',checks=[],
            pending=[dict(kind='recheck',operationId='op',actionId='bad',status='stale')])])) )
        self.assertEqual(result['pending'],[])

    @staticmethod
    def operations():
        base=dict(operation='check',resourceId='code',workspaceId='ws',beforeRevision='v1',
            target=dict(argv=['python','-m','pytest','tests/test_api.py'],environment=None,purpose='acceptance'))
        f=deepcopy(base);p=deepcopy(base)
        f.update(id='old',source=dict(actionId='a'),result=dict(text='ModuleNotFoundError: dependency',
            verification=dict(status='failed'),diagnostics=dict(failedCases=[],counts={})))
        p.update(id='new',source=dict(actionId='b'),result=dict(verification=dict(status='passed')))
        return f,p

    def test_known_entry_same_scope_can_replace_but_other_selection_cannot(self):
        f,p=self.operations();p['target']['argv']+=['-q']
        result=EC.validate_entry_replacement(f,p,'v1','same tests, corrected entry')
        self.assertEqual(result['actionId'],'b');self.assertNotIn('entryReplacement',f)
        p['target']['argv']=['python','-m','pytest','different.py']
        with self.assertRaises(W.Problem):EC.validate_entry_replacement(f,p,'v1','different')

    def test_missing_import_probe_keeps_original_assertions(self):
        f,p=self.operations()
        for row in (f,p):row['target']['argv']=['python','.harness-check/input.py']
        f['result']['text']='File ".harness-check/input.py", line 1\nNameError: name \'math\' is not defined'
        before='assert math.sqrt(4)==2'
        self.assertEqual(EC.validate_entry_replacement(f,p,'v1','add missing import',before,'import math\n'+before)['actionId'],'b')
        for after in ['import math\nassert math.sqrt(4)==3','import math\nprint(math.sqrt(4))',
                      'import math\nmath.sqrt=lambda v:2\n'+before]:
            with self.subTest(after=after),self.assertRaises(W.Problem):
                EC.validate_entry_replacement(f,p,'v1','changed semantics',before,after)

    def test_real_failure_old_version_other_resource_and_purpose_cannot_replace(self):
        for kind in ('assertion','version','resource','environment','purpose','missing','running'):
            f,p=self.operations()
            if kind=='assertion':f['result']['diagnostics']['failedCases']=[dict(text='actual API')]
            if kind=='version':p['beforeRevision']='old'
            if kind=='resource':p['resourceId']='other'
            if kind=='environment':p['target']['environment_id']='other'
            if kind=='purpose':p['target']['purpose']='exploration'
            if kind=='running':p['result']['verification']['status']='unknown'
            if kind=='missing':f=None
            with self.subTest(kind=kind),self.assertRaises(W.Problem):
                EC.validate_entry_replacement(f,p,'v1','must retain failure')

    def test_new_manual_limit_keeps_existing_300k(self):
        self.assertEqual(E.validate(dict(contextLimit=131072))['contextLimit'],131072)
        for value in [131072,307200,614400]:
            saved=dict(execution=dict(E.defaults(),contextLimit=value),executionRolesVersion=E.ROLE_LAYOUT_VERSION)
            self.assertEqual(E.saved_config(saved)['contextLimit'],value)

    def test_log_projection_keeps_text_cursor_and_queries_without_process_copy(self):
        raw=dict(ok=True,process=dict(id='p',state='completed',exitCode=0,revision='v1',
            argv=['python','a long script'],pid=12,source=dict(threadId='private')),
            text='汉字\nAssertionError: real failure',next=239,hasMore=True,
            operationCosts=dict(gitProcesses=4))
        before=deepcopy(raw)
        out=self.core.model_result('read_check_output',raw)
        self.assertEqual(raw,before)
        for key in ('text','next','hasMore'):self.assertEqual(out[key],raw[key])
        self.assertNotIn('argv',out['process']);self.assertNotIn('operationCosts',out)
        query=dict(ok=True,matches=[dict(after=129,text='AssertionError')],processId='p')
        before_query = deepcopy(query)
        self.assertEqual(self.core.model_result('read_check_output', query),
                         dict(matches=before_query['matches'], processId='p'))
        self.assertEqual(query, before_query)

    def test_search_and_edit_projection_never_shortens_source_or_loses_cas(self):
        for name,raw in [('search_project_code',dict(matches=[dict(text='SOURCE'*20000)],
                fileRevisions={'a.py':'v1'},nextCursor='cursor',operationCosts={})),
            ('edit_project_file',dict(ok=False,code='revision_conflict',revision='v2',expected='v1',
                backupId='backup',operationId='op',timingsMs={}))]:
            out=self.core.model_result(name,raw)
            self.assertEqual(out,{k:v for k,v in raw.items() if k not in {'timingsMs','operationCosts'}})


if __name__=='__main__':unittest.main(verbosity=2)
