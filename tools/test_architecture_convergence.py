"""Regression seams for memory facts and Skill pages; no model/network calls."""
from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop import memory_runtime as R, memory_service as M, memory_learning as L, skills as S
from loop import context_inspection as CI
from tools import test_memory_runtime as memory_tests


class MemoryFixture(unittest.TestCase):
    def setUp(self):
        self.f=memory_tests.Runtime();self.f.setUp();self.addCleanup(self.f.doCleanups)
        self.ident=self.f.a
        self.session,_=self.f.owner(self.ident)


class Performance(MemoryFixture):
    def test_empty_and_unconditional_memory_do_not_query_git(self):
        with patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            self.assertEqual(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'],[])
            R.prepare_body(self.session,'executor',dict(messages=[dict(role='user',content='Task')]))
        self.f.add(self.ident)
        with patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            self.assertTrue(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'][0]['selected'])
            self.assertIn('An observed project fact',str(R.prepare_body(self.session,'executor',dict(messages=[]))))

    def test_disabled_and_unselected_branch_nodes_do_not_query_git(self):
        fact=self.f.add(self.ident,branches=['main'])
        with patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            self.assertFalse(M.resolve(self.ident,mode='off',include_external_habits=False,details=False)['nodes'][0]['selected'])
            preferences=CI.preferences(self.ident)
            CI.configure(self.ident,dict(scope='conversation',expectedRevision=preferences['revision'],values=dict(facts=False)))
            self.assertFalse(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'][0]['selected'])
        preferences=CI.preferences(self.ident)
        CI.configure(self.ident,dict(scope='conversation',expectedRevision=preferences['revision'],values=dict(facts=True)))
        M.mutate(self.ident,dict(operation='configure',expectedRevision=M.target(self.ident)[0].load()['revision'],id=fact['id'],on=False,mode='full'))
        with patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            self.assertFalse(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'][0]['selected'])

    def test_relevant_branch_is_checked_fresh_and_explicit_branch_is_reused(self):
        self.f.add(self.ident,branches=['main'])
        with patch.object(M,'current_branch',side_effect=['main','other']) as branch:
            self.assertTrue(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'][0]['selected'])
            self.assertFalse(M.resolve(self.ident,include_external_habits=False,details=False)['nodes'][0]['selected'])
            self.assertEqual(branch.call_count,2)
        with patch.object(M,'current_branch',side_effect=AssertionError('explicit branch is already known')):
            self.assertTrue(M.resolve(self.ident,branch='main',include_external_habits=False,details=False)['nodes'][0]['selected'])

    def test_unconditional_memory_model_body_matches_explicit_known_branch(self):
        self.f.add(self.ident)
        resolve=M.resolve
        def known(*args,**kwargs):
            kwargs['branch']='main'
            return resolve(*args,**kwargs)
        body=dict(messages=[dict(role='user',content='Task')])
        with patch.object(M,'resolve',side_effect=known):
            expected=R.prepare_body(self.session,'executor',body)
        with patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            actual=R.prepare_body(self.session,'executor',body)
        self.assertEqual(dict(actual),dict(expected))

    def test_unreadable_branch_node_does_not_query_git_or_expose_body(self):
        self.f.add(self.ident,branches=['main'])
        with patch.object(M,'permitted',return_value=False),patch.object(M,'current_branch',side_effect=AssertionError('unneeded Git')):
            view=M.resolve(self.ident,include_external_habits=False,details=False)
        self.assertFalse(view['nodes'][0]['selected']);self.assertEqual(view['nodes'][0]['body'],'')

    def test_source_permissions_are_reused_only_within_one_view(self):
        self.f.add(self.ident,branches=['main'])
        with patch.object(M,'permitted',side_effect=[True,False]) as access,patch.object(M,'current_branch',return_value='main') as branch:
            first=M.resolve(self.ident,include_external_habits=False,details=False)
            second=M.resolve(self.ident,include_external_habits=False,details=False)
        self.assertTrue(first['nodes'][0]['selected']);self.assertFalse(second['nodes'][0]['selected'])
        self.assertEqual(second['nodes'][0]['body'],'');self.assertEqual(access.call_count,2);self.assertEqual(branch.call_count,1)


class MemoryFacts(MemoryFixture):
    def page_body(self,page):
        return dict(messages=[dict(role='assistant',content='',tool_calls=[dict(id='memory',type='function',function=dict(name='read_memory_tree',arguments='{}'))]),
            dict(role='tool',tool_call_id='memory',content=json.dumps(page))])

    def test_cross_run_failure_keeps_facts_without_stale_node_payload(self):
        page=dict(ok=False,code='memory_denied',error='REAL_READ_FAILURE',
            _harnessEvidence=dict(actionId='old-action',runId='old-run'),nodes=[dict(body='REVOKED_PAYLOAD')])
        body=self.page_body(page);original=deepcopy(body)
        result=R.prepare_body(self.session,'executor',body)
        projected=json.loads(result['messages'][-1]['content'])
        for key in ('ok','code','error','_harnessEvidence'):self.assertEqual(projected[key],page[key])
        self.assertNotIn('REVOKED_PAYLOAD',json.dumps(projected));self.assertEqual(body,original)
        self.assertEqual(result['messages'][-1]['tool_call_id'],'memory')

    def test_current_failure_is_preserved_and_old_success_is_refreshed(self):
        failed=dict(ok=False,code='memory_denied',error='REAL_CURRENT_FAILURE',_harnessEvidence=dict(runId=self.session.run_id))
        self.assertEqual(json.loads(R.prepare_body(self.session,'executor',self.page_body(failed))['messages'][-1]['content']),failed)
        page=dict(ok=True,selectionVersion='old',nodes=[dict(body='OLD_BODY')],_harnessEvidence=dict(runId='old-run'))
        result=R.prepare_body(self.session,'executor',self.page_body(page))
        self.assertNotIn('OLD_BODY',str(result));self.assertIn('旧结果',result['messages'][-1]['content'])

    def test_automatic_delivery_records_injection_not_adoption_or_check(self):
        fact=self.f.add(self.ident)
        R.prepare_body(self.session,'executor',dict(messages=[]))
        R.delivered(self.session,'executor');R.delivered(self.session,'executor')
        node=M.target(self.ident)[0].load()['nodes'][fact['id']]
        self.assertEqual([e['kind'] for e in node['evidence']],['injected'])
        self.assertFalse(L.eligible(node)['eligible'])
        self.assertIn('带入',json.dumps(L.eligible(node),ensure_ascii=False))
        self.assertFalse(any(e['kind']=='check' for e in node['evidence']))


class SkillPages(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory(prefix='modot-skill-pages-');self.addCleanup(self.directory.cleanup)
        self.root=Path(self.directory.name);self.project=self.root/'project';self.project.mkdir()
        self.user=self.root/'user';self.user.mkdir()
        env=patch.dict(os.environ,HARNESS_SKILLS=str(self.user));env.start();self.addCleanup(env.stop)
        self.folder=self.user/'method';self.folder.mkdir();self.file=self.folder/'SKILL.md'
        self.write('A'*20010)

    def write(self,body,meta=''):
        self.file.write_text('---\nname: method\n'+meta+'---\n'+body,'utf8')

    def test_same_version_pages_use_returned_token(self):
        first=S.load('method',self.project)
        self.assertTrue('source_token' in first,'page needs a source token')
        second=S.load('method',self.project,first['nextOffset'],expected_source=first['source_token'])
        self.assertEqual(first['body']+second['body'],'A'*20010)
        self.assertEqual(first['source_token'],second['source_token'])

    def test_changed_or_missing_token_cannot_mix_pages(self):
        first=S.load('method',self.project);self.assertTrue('source_token' in first,'page needs a source token')
        missing=S.load('method',self.project,first['nextOffset'])
        self.assertFalse(missing['ok']);self.assertEqual(missing['code'],'skill_changed')
        self.write('B'*20010)
        changed=S.load('method',self.project,first['nextOffset'],expected_source=first['source_token'])
        self.assertFalse(changed['ok']);self.assertEqual(changed['code'],'skill_changed');self.assertNotIn('body',changed)
        self.assertEqual(S.load('method',self.project)['body'],'B'*20000)

    def test_same_name_source_switch_is_detected(self):
        first=S.load('method',self.project);self.assertTrue('source_token' in first,'page needs a source token')
        folder=self.project/'.harness/skills/method';folder.mkdir(parents=True)
        (folder/'SKILL.md').write_bytes(self.file.read_bytes())
        value=S.load('method',self.project,first['nextOffset'],expected_source=first['source_token'])
        self.assertFalse(value['ok']);self.assertEqual(value['code'],'skill_changed');self.assertNotIn('body',value)

    def test_invocation_flags_are_still_checked_on_every_page(self):
        first=S.load('method',self.project);self.assertTrue('source_token' in first,'page needs a source token')
        self.write('PRIVATE_NEW_BODY','disable-model-invocation: true\n')
        value=S.load('method',self.project,first['nextOffset'],expected_source=first['source_token'])
        self.assertFalse(value['ok']);self.assertNotIn('PRIVATE_NEW_BODY',json.dumps(value));self.assertNotIn('body',value)

    def test_deleted_source_cannot_resume(self):
        first=S.load('method',self.project);self.file.unlink()
        value=S.load('method',self.project,first['nextOffset'],expected_source=first['source_token'])
        self.assertFalse(value['ok']);self.assertEqual(value['code'],'skill_changed');self.assertNotIn('body',value)


if __name__=='__main__':unittest.main()
