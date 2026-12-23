"""Retention, immutable formatted history and current authorization contracts."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import tool_spill as S,evidence as E,workbench as W
from loop.session import Session
from loop.tools import set_call,reset_call,current_call
from tools import test_history_retrieval as H
from tools.test_conversations import ConversationFixture


class RetentionTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.session=SimpleNamespace(dir=Path(temp.name));self.rows=[];self.aid='a'*32
        self.actual_access=S.access_version
        patcher=patch.object(S,'access_version',return_value='f'*64);patcher.start();self.addCleanup(patcher.stop)

    def payload(self,out,**kw):
        return S.payload(out,self.session,action_id=self.aid,run_id='run',tool_name='test_tool',
            recoverable=True,record=lambda kind,**fields:self.rows.append(dict(act=kind,**fields)),**kw)

    def test_small_and_medium_outputs_are_complete_without_legacy_12000_char_cutoff(self):
        for length in (20,13000,40000):
            value={'ok':True,'text':'x'*length};raw=self.payload(value)
            self.assertEqual(raw,json.dumps(value,ensure_ascii=False));self.assertNotIn('spill',json.loads(raw))
        self.assertEqual(self.rows,[])

    def test_failure_facts_head_tail_exact_omission_and_saved_formatted_text(self):
        value=dict(ok=False,verification={'status':'failed','revision':'v2'},error='actual failure',
            diagnostics={'firstFailure':{'text':'MIDDLE_FAILURE'}},text='HEAD\n'+'line😀汉字\n'*20000+'\nTAIL',
            _harnessEvidence={'actionId':self.aid,'runId':'run'})
        frozen=deepcopy(value);raw=json.dumps(value,ensure_ascii=False);body=json.loads(self.payload(value))
        self.assertEqual(value,frozen);self.assertFalse(body['ok']);self.assertEqual(body['verification'],value['verification'])
        self.assertEqual(body['diagnostics'],value['diagnostics'])
        self.assertTrue(raw.startswith(body['head']));self.assertTrue(raw.endswith(body['tail']))
        self.assertGreater(len(body['head']),0);self.assertGreater(len(body['tail']),0)
        self.assertLessEqual(S.estimate_text(json.dumps(body,ensure_ascii=False)),S.MAX_INLINE_TOKENS)
        self.assertEqual(body['spill']['omittedBytes'],len(raw.encode())-len(body['head'].encode())-len(body['tail'].encode()))
        saved=(self.session.dir/'model-output'/(self.aid+'.txt')).read_bytes()
        self.assertEqual(saved,raw.encode());self.assertEqual(hashlib.sha256(saved).hexdigest(),body['spill']['hash'])
        self.assertEqual(body['spill']['read']['arguments']['view'],'formatted')
        self.assertEqual(self.rows[0]['act'],'model_output')

    def test_bounded_code_requirements_and_formatted_pages_never_spill_twice(self):
        cases=[('code',dict(text='"\\'*25000,startLine=1,endLine=1000)),
            ('requirements',dict(text='"'*12000,next=12000,hasMore=True)),
            ('formatted',dict(text='"'*50000,next=50000,hasMore=True,format=S.FORMAT))]
        for policy,value in cases:
            self.assertEqual(self.payload(value,page_policy=policy),json.dumps(value,ensure_ascii=False))
        self.assertEqual(self.rows,[])

    def test_storage_failure_missing_reader_or_notice_budget_keeps_full_inline(self):
        value={'ok':False,'error':'real error','text':'x'*80000};raw=json.dumps(value,ensure_ascii=False)
        with patch.object(S,'save',side_effect=OSError('disk full')):
            self.assertEqual(self.payload(value),raw)
        self.assertEqual(self.payload(value,cap=4),raw)
        self.assertTrue(all(r['act']=='tool_spill_warning' for r in self.rows))
        self.assertEqual(S.payload(value,self.session,action_id=self.aid,run_id='run',tool_name='test',
            recoverable=False,record=lambda *a,**kw:None),raw)

    def test_immutable_identity_does_not_overwrite_a_previous_result(self):
        first=b'first';S.save(self.session.dir,self.aid,first)
        self.assertEqual(S.save(self.session.dir,self.aid,first)['bytes'],5)
        with self.assertRaises(ValueError):S.save(self.session.dir,self.aid,b'different')
        self.assertEqual((self.session.dir/'model-output'/(self.aid+'.txt')).read_bytes(),first)

    def test_partial_write_is_not_published_and_full_content_stays_inline(self):
        value={'ok':True,'text':'x'*80000}
        with patch('loop.tool_spill.os.fsync',side_effect=OSError('sync failed')):
            self.assertEqual(self.payload(value),json.dumps(value,ensure_ascii=False))
        self.assertFalse((self.session.dir/'model-output'/(self.aid+'.txt')).exists())
        self.assertEqual([r['act'] for r in self.rows],['tool_spill_warning'])

    def test_scalar_results_do_not_gain_a_fabricated_success_flag(self):
        result=json.loads(self.payload(['x'*80000]))
        self.assertNotIn('ok',result);self.assertIn('spill',result)

    def test_named_resource_binding_ignores_unrelated_scope_changes(self):
        resources=[dict(id='r',kind='code',path='fixed-root',permission='read')]
        with patch('loop.projects.scope',side_effect=lambda ident:{'resources':resources}):
            first=self.actual_access('session',['r'])
            resources.append(dict(id='unrelated',kind='code',path='other-root',permission='read'))
            self.assertEqual(self.actual_access('session',['r']),first)
            resources[0]['permission']='none'
            self.assertNotEqual(self.actual_access('session',['r']),first)
        self.payload({'ok':True,'text':'x'*80000},args={'resource_id':'r'})
        self.assertEqual(self.rows[0]['formattedOutput']['resourceIds'],['r'])


class FormattedHistoryTests(ConversationFixture,unittest.TestCase):
    source=H.HistoryTests.source
    fixture=H.HistoryTests.fixture

    def retained(self,args=None):
        thread,aid,root=self.fixture()
        token=set_call(dict(current_call(),role='executor'));self.addCleanup(reset_call,token)
        session=Session(self.root/thread['id'])
        value={'formatted':'HEAD\n'+'原始排版😀\\"\n'*14000+'\nTAIL','_harnessEvidence':{'actionId':aid,'runId':'run'}}
        raw=json.dumps(value,ensure_ascii=False)
        preview=S.payload(value,session,action_id=aid,run_id='run',tool_name='inspect_delivery',
            args=args,recoverable=True,record=lambda kind,**kw:session.emit(kind,run_id='run',**kw))
        self.assertIn('spill',json.loads(preview))
        return thread,aid,root,raw

    def test_complete_formatted_pages_survive_restart_without_rerender_or_replay(self):
        thread,aid,root,raw=self.retained()
        before=(self.root/thread['id']/'events.jsonl').read_bytes()
        with patch('loop.tool_results.project',side_effect=AssertionError('must not rerender')):
            page=E.tool_read(root,aid,'run',view='formatted');text=page['text'];self.assertTrue(page['complete'])
            self.assertEqual(page['format'],S.FORMAT);self.assertLessEqual(len(page['text'].encode()),S.PAGE_BYTES)
            while page['hasMore']:
                page=E.tool_read(root,aid,'run',view='formatted',after=page['next'],evidence_revision=page['evidenceRevision'])
                text+=page['text']
        self.assertEqual(text,raw)
        self.assertEqual((self.root/thread['id']/'events.jsonl').read_bytes(),before)
        raw_page=E.tool_read(root,aid,'run')
        self.assertNotEqual(raw_page['text'],text[:len(raw_page['text'])])

    def test_old_index_rebuild_retains_raw_records_and_finds_new_formatted_anchor(self):
        thread,aid,root,raw=self.retained()
        original=E._merge
        def legacy_merge(db,row,position,source):
            if row.get('act')!='model_output':return original(db,row,position,source)
        with patch.object(E,'PROJECTION_VERSION',6),patch.object(E,'_merge',side_effect=legacy_merge):
            old=E.detail(thread['id'],aid,self.sv)
            self.assertNotIn('formattedOutput',old)
        page=E.tool_read(root,aid,'run',view='formatted')
        self.assertEqual(page['text'],raw[:len(page['text'])])
        self.assertTrue(E.tool_read(root,aid,'run')['historicalEvidence'])

    def test_wrong_run_role_revision_and_cursor_are_explicit_failures(self):
        _,aid,root,_=self.retained()
        for params in (dict(run_id='other'),dict(run_id='run',after=1),
                dict(run_id='run',evidence_revision='stale'),dict(run_id='run',after=-1)):
            with self.assertRaises(W.Problem):E.tool_read(root,aid,view='formatted',**params)
        token=set_call(dict(current_call(),role='reviewer'))
        try:
            with self.assertRaises(W.Problem) as error:E.tool_read(root,aid,'run',view='formatted')
            self.assertEqual(error.exception.code,'wrong_role')
        finally:reset_call(token)

    def test_missing_changed_and_revoked_formatted_output_never_becomes_raw_summary(self):
        thread,aid,root,_=self.retained();path=self.root/thread['id']/'model-output'/(aid+'.txt')
        data=path.read_bytes();path.write_bytes(b'X'+data[1:])
        with self.assertRaises(W.Problem) as error:E.tool_read(root,aid,'run',view='formatted')
        self.assertEqual(error.exception.code,'evidence_changed')
        path.write_bytes(data)
        with patch.object(S,'access_version',return_value='changed'):
            with self.assertRaises(W.Problem) as error:E.tool_read(root,aid,'run',view='formatted')
            self.assertEqual(error.exception.code,'resource_denied')
        path.unlink()
        with self.assertRaises(W.Problem) as error:E.tool_read(root,aid,'run',view='formatted')
        self.assertEqual(error.exception.code,'formatted_output_missing')

    def test_matching_snapshot_cannot_override_a_current_denied_read_grant(self):
        for args,resource_denied in ((None,True),({'plugin_id':'disabled'},False)):
            thread,aid,root,_=self.retained(args)
            meta=E.detail(thread['id'],aid,self.sv)['formattedOutput']
            denied=dict(id='revoked',kind='code',path=str(root),permission='none')
            with patch.object(S,'access_version',return_value=meta['accessVersion']), \
                    patch('loop.projects.scope',return_value={'resources':[denied] if resource_denied else []}), \
                    patch('loop.plugins.grants',return_value=[]):
                with self.assertRaises(W.Problem) as error:E.tool_read(root,aid,'run',view='formatted')
            self.assertEqual(error.exception.code,'resource_denied')

    def test_legacy_action_has_only_raw_view_and_other_session_cannot_read(self):
        _,aid,root=self.fixture()
        self.assertTrue(E.tool_read(root,aid,'run')['historicalEvidence'])
        with self.assertRaises(W.Problem):E.tool_read(root,aid,'run',view='formatted')
        other,_aid,_root,_raw=self.retained()
        _,stranger=self.call('POST');token=set_call(dict(sessionId=stranger['id'],runId='current',role='executor'))
        try:
            with self.assertRaises(W.Problem):E.tool_read(root,_aid,'run',view='formatted')
        finally:reset_call(token)


if __name__=='__main__':unittest.main()
