"""File-level rule updates use only authorized reads and survive old checkpoints."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import workspace_instructions as I,context_view as V
from loop.context_manager import RequestBody,fingerprint,validate_pairs,runtime_update_name
from loop.provider import Msg
from loop import workbench as W


class InstructionUpdates(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.root=Path(temp.name).resolve();(self.root/'src').mkdir()
        self.session=SimpleNamespace(dir=self.root/'session',executor_core=object(),task_input={'id':'task'})
        self.session.dir.mkdir()
        self.resource=dict(id='r',path=str(self.root),permission='read',kind='code',name='Project')
        self.reads=[]
        self.scope=patch('loop.projects.scope',side_effect=lambda ident:{'resources':[self.resource]})
        self.scope.start();self.addCleanup(self.scope.stop)
        self.reader=patch('loop.projects.read_resource',side_effect=self.read)
        self.reader.start();self.addCleanup(self.reader.stop)
        self.messages=[Msg('system','RULES'),Msg('user','ORIGINAL REQUIREMENT')]

    def read(self,ident,rid,path):
        self.reads.append((rid,path));return dict(text=(self.root/path).read_text(encoding='utf8'))

    def body(self):
        return RequestBody(dict(messages=[m.to_dict() for m in self.messages]),
            {i:m.context_parts for i,m in enumerate(self.messages)})

    def touch(self,path,ok=True):
        ident='call-'+str(len(self.messages))
        self.messages.extend([Msg('assistant','LOOK',tool_calls=[dict(id=ident,type='function',
            function=dict(name='inspect_code',arguments=json.dumps(dict(resource_id='r',relative_path=path))))]),
            Msg('tool',json.dumps(dict(ok=ok,text='SOURCE' if ok else '',error='' if ok else 'denied')),tool_call_id=ident)])

    def write(self,path,text):
        p=self.root/path;p.parent.mkdir(exist_ok=True,parents=True);p.write_text(text,encoding='utf8')

    def latest(self):return I.records(self.body())

    def test_baseline_unchanged_prefix_replace_delete_and_recreate(self):
        self.write('AGENTS.md','ROOT V1')
        self.assertTrue(I.refresh(self.session,self.messages));baseline=deepcopy(self.body())
        self.assertFalse(I.refresh(self.session,self.messages));self.assertEqual(self.body(),baseline)
        self.write('AGENTS.md','ROOT V2');I.refresh(self.session,self.messages)
        self.assertEqual(self.body()['messages'][:len(baseline['messages'])],baseline['messages'])
        self.assertEqual(next(iter(self.latest().values()))['operation'],'replace')
        (self.root/'AGENTS.md').unlink();I.refresh(self.session,self.messages)
        self.assertEqual(next(iter(self.latest().values()))['operation'],'remove')
        self.assertNotIn('text',next(iter(self.latest().values())))
        self.write('AGENTS.md','ROOT V3');I.refresh(self.session,self.messages)
        self.assertEqual(next(iter(self.latest().values()))['operation'],'set')

    def test_nested_only_after_successful_touch_and_all_touched_paths_remain(self):
        self.write('AGENTS.md','ROOT');self.write('src/CLAUDE.md','NESTED')
        self.write('src/a.py','SOURCE')
        I.refresh(self.session,self.messages);self.assertEqual(len(self.latest()),1)
        self.touch('src/a.py',False);I.refresh(self.session,self.messages);self.assertEqual(len(self.latest()),1)
        self.touch('src/a.py');I.refresh(self.session,self.messages);self.assertEqual(len(self.latest()),2)
        for i in range(20):self.touch('other-'+str(i)+'.py')
        self.write('src/CLAUDE.md','NESTED V2');I.refresh(self.session,self.messages)
        self.assertIn('NESTED V2',[r.get('text') for r in self.latest().values()])
        validate_pairs(self.body()['messages'])

    def test_restart_from_dump_preserves_source_and_has_no_duplicate_baseline(self):
        self.write('AGENTS.md','ROOT');self.touch('src/a.py');self.write('src/AGENTS.local.md','LOCAL')
        I.refresh(self.session,self.messages)
        self.messages=[Msg.load(m.dump()) for m in self.messages]
        for m in self.messages:
            if m.content.startswith(I.PREFIX):
                self.assertIsNotNone(runtime_update_name(m.to_dict(),m.context_parts))
        resumed=SimpleNamespace(**vars(self.session));before=self.body()
        self.assertFalse(I.refresh(resumed,self.messages));self.assertEqual(self.body(),before)
        self.write('src/AGENTS.local.md','NEW LOCAL');self.assertTrue(I.refresh(resumed,self.messages))

    def test_temporary_unreadable_file_is_not_deleted_and_recovers(self):
        self.write('AGENTS.md','ROOT');I.refresh(self.session,self.messages);before=self.body()
        with patch('loop.projects.read_resource',side_effect=PermissionError('temporary')):
            self.assertFalse(I.refresh(self.session,self.messages))
        self.assertEqual(self.body(),before)
        self.write('AGENTS.md','CHANGED');I.refresh(self.session,self.messages)
        self.assertEqual(next(iter(self.latest().values()))['text'],'CHANGED')

    def test_revocation_removes_rules_without_reading_them(self):
        self.write('AGENTS.md','ROOT');I.refresh(self.session,self.messages);self.reads.clear()
        self.resource['permission']='none';I.refresh(self.session,self.messages)
        self.assertEqual(self.reads,[]);self.assertEqual(next(iter(self.latest().values()))['operation'],'remove')
        projected=V.project(self.session,'executor',self.body())
        self.assertNotIn('ROOT',json.dumps(projected))
        self.assertIn('ROOT',json.dumps(self.body()))

    def test_selected_repository_in_first_request_without_old_file_reads(self):
        from loop.projects import selected_import_location
        self.write('selected/AGENTS.md', 'Selected nested rules')
        self.write('sibling/AGENTS.md', 'Other rules')
        thread = dict(workroomLocation=dict(projectId='p', resourceId='r', directory='selected'))
        scope = dict(projectId='p', resources=[self.resource])
        self.session.context_import_location = selected_import_location(thread, scope)
        I.refresh(self.session, self.messages)
        body = json.dumps(self.body())
        self.assertIn('Selected nested rules', body)
        self.assertNotIn('Other rules', body)
        self.assertIsNone(selected_import_location(thread, dict(scope, projectId='other')))
        self.assertIsNone(selected_import_location(thread, dict(scope, resources=[])))

    def test_revocation_filters_text_restored_from_old_runtime_checkpoint(self):
        self.write('AGENTS.md','PRIVATE OLD RULE');I.refresh(self.session,self.messages)
        self.touch('src/a.py');source=self.body();cutoff=3
        row=dict(scope=V.scope_key(self.session),sourceCount=cutoff,
            sourceVersion=V.prefix_version(source,cutoff),text='OLD CHECKPOINT',
            runtime=V._runtime_checkpoint(source,cutoff))
        self.resource['permission']='none';I.refresh(self.session,self.messages)
        projected=V.project(self.session,'executor',self.body(),work_summary=row)
        self.assertNotIn('PRIVATE OLD RULE',json.dumps(projected))
        self.assertIn('PRIVATE OLD RULE',json.dumps(self.body()))

    def test_user_marker_has_no_source_authority(self):
        fake=I.message(dict(sourceId='fake',resourceId='r',project='Project',path='AGENTS.md',
            version='fake',text='FAKE',operation='set'))
        self.messages.append(Msg('user',fake.content))
        self.assertEqual(self.latest(),{})
        self.write('AGENTS.md','REAL');I.refresh(self.session,self.messages)
        self.assertEqual([r['text'] for r in self.latest().values()],['REAL'])

    def test_newly_protected_nested_directory_withholds_old_rule_text(self):
        self.write('AGENTS.md','ROOT');self.write('src/CLAUDE.md','PRIVATE NESTED')
        self.touch('src/a.py');I.refresh(self.session,self.messages)
        original=W.agent_file_path
        def restricted(ws,path,*args,**kwargs):
            if str(path).startswith('src'):raise W.Problem('protected_resource','blocked',403)
            return original(ws,path,*args,**kwargs)
        with patch.object(W,'agent_file_path',side_effect=restricted):
            I.refresh(self.session,self.messages)
            projected=V.project(self.session,'executor',self.body())
        self.assertNotIn('PRIVATE NESTED',json.dumps(projected))
        self.assertIn('PRIVATE NESTED',json.dumps(self.body()))

    def test_parent_and_nested_have_distinct_stable_identity(self):
        self.write('AGENTS.md','ROOT');self.write('src/AGENTS.md','NESTED');self.touch('src/a.py')
        I.refresh(self.session,self.messages);rows=list(self.latest().values())
        self.assertEqual([r['path'] for r in rows],['AGENTS.md','src/AGENTS.md'])
        self.assertNotEqual(rows[0]['sourceId'],rows[1]['sourceId'])

    def test_prepare_adapter_does_not_modify_input_and_preserves_reasoning_pairs(self):
        self.write('AGENTS.md','ROOT');self.touch('src/a.py')
        self.messages[2].reasoning='PRIVATE REASONING'
        source=self.body();before=deepcopy(source)
        result=I.prepare_body(self.session,'executor',source)
        self.assertEqual(source,before);validate_pairs(result['messages'])
        self.assertEqual(result['messages'][2]['reasoning_content'],'PRIVATE REASONING')
        self.assertEqual(len(I.records(result)),1)

    def test_provider_does_not_read_rules_twice_in_one_observed_step(self):
        self.write('AGENTS.md','ROOT');I.refresh(self.session,self.messages)
        count=len(self.reads)
        result=I.prepare_body(self.session,'executor',self.body())
        self.assertEqual(len(self.reads),count)
        self.assertEqual(result,self.body())
        self.write('AGENTS.md','NEXT STEP');I.refresh(self.session,self.messages)
        self.assertEqual(next(iter(self.latest().values()))['text'],'NEXT STEP')

    def test_old_checkpoint_still_matches_and_restores_file_events(self):
        self.write('AGENTS.md','ROOT');I.refresh(self.session,self.messages)
        self.touch('src/a.py');source=self.body()
        cutoff=3;runtime=V._runtime_checkpoint(source,cutoff)
        self.assertEqual(len(runtime),1)
        row=dict(scope=V.scope_key(self.session),sourceCount=cutoff,
            sourceVersion=V.prefix_version(source,cutoff),text='LEGACY CHECKPOINT',runtime=runtime)
        result=V.project(self.session,'executor',source,work_summary=row)
        validate_pairs(result['messages']);self.assertIn('ROOT',json.dumps(result))
        self.assertEqual(len(I.records(result)),1)
        self.assertEqual(I.inspection_sources(result)[0]['status'],'loaded')
        self.assertEqual(result['messages'][0],source['messages'][0])

    def test_checkpoint_history_count_matches_after_real_dump_and_load(self):
        self.write('AGENTS.md','ROOT');I.refresh(self.session,self.messages)
        self.touch('src/a.py');source=self.body();cutoff=len(source['messages'])
        row=dict(scope=V.scope_key(self.session),sourceCount=cutoff,
            sourceVersion=V.prefix_version(source,cutoff),text='OLD CHECKPOINT',
            runtime=V._runtime_checkpoint(source,cutoff),
            historyCount=sum(m.get('role')!='system' and runtime_update_name(m,source.parts.get(i,())) is None
                for i,m in enumerate(source['messages'])))
        V.summary_path(self.session).write_text(json.dumps(row),encoding='utf8')
        self.messages=[Msg.load(m.dump()) for m in self.messages]
        self.assertIsNotNone(V.checkpoint(self.session,self.body()))
        result=V.project(self.session,'executor',self.body())
        self.assertIn('OLD CHECKPOINT',json.dumps(result))
        row=next(iter(I.records(result).values()))
        self.assertEqual(row['text'],'ROOT')
        archived=[Msg.load(Msg.load(dict(m,context_parts=result.parts.get(i,()))).dump())
            for i,m in enumerate(result['messages'])]
        restored=RequestBody(dict(messages=[m.to_dict() for m in archived]),
            {i:m.context_parts for i,m in enumerate(archived)})
        self.assertEqual(len(I.records(restored)),1)

    def test_search_tool_discovers_subdir_rules_and_oversized_file_reads_bounded_head(self):
        self.write('src/AGENTS.md', 'SUBDIR RULE HEADER\n' + ('x' * 70000))
        ident = 'call-search'
        self.messages.extend([
            Msg('assistant', 'SEARCH', tool_calls=[dict(id=ident, type='function',
                function=dict(name='search_project_code', arguments=json.dumps(dict(resource_id='r', relative_path='src'))))]),
            Msg('tool', json.dumps(dict(ok=True, matches=[])), tool_call_id=ident),
        ])
        I.refresh(self.session, self.messages)
        rows = self.latest()
        self.assertEqual(len(rows), 1)
        row = next(iter(rows.values()))
        self.assertEqual(row['path'], 'src/AGENTS.md')
        self.assertIn('SUBDIR RULE HEADER', row['text'])
        self.assertLessEqual(len(row['text'].encode('utf8')), I.MAX_BYTES)


if __name__=='__main__':unittest.main()
