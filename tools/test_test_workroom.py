"""Fixed workroom scenarios, no remote models or product task answers."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from loop import test_workroom as R, workbench as W


class WorkroomTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        p=patch.object(W,'home',return_value=self.root/'store');p.start();self.addCleanup(p.stop)

    def save(self,script='assert params["n"] == 4',**more):
        return R.manage('thread','task','save',definition=dict(name='fixed',script=script,defaults={'n':4},**more))

    def execute(self,ref,parameters=None,env=None):
        text,identity=R.resolve('thread','task',{k:ref[k] for k in ('id','version')},parameters)
        target=Path(tempfile.mkdtemp(dir=self.root));stage=target/'.harness-check';stage.mkdir()
        script=stage/'input.py';script.write_text(text,encoding='utf8')
        p=subprocess.run([sys.executable,str(script)],cwd=target,env=dict(os.environ,**(env or {})),
                         capture_output=True,text=True,encoding='utf8',errors='replace')
        return p,R.collect(target),identity

    def test_immutable_versions_cas_and_scope(self):
        old=self.save();identity={k:old[k] for k in ('id','version')}
        new=R.manage('thread','task','save',scenario_id=old['id'],expected_version=old['version'],
                     definition=dict(name='fixed',script='assert False'))
        self.assertNotEqual(old['version'],new['version'])
        self.assertIn('params',R.manage('thread','task','read',**dict(scenario_id=identity['id'],version=identity['version']))['definition']['script'])
        with self.assertRaises(W.Problem):R.manage('thread','task','save',scenario_id=old['id'],definition=dict(name='x',script='pass'))
        with self.assertRaises(W.Problem):R.manage('thread','other-task','read',old['id'],old['version'])
        self.assertEqual(self.execute(old)[1]['status'],'passed')
        self.assertEqual(self.execute(new)[1]['status'],'failed')

    def test_parameters_and_helper_participate_in_material_identity(self):
        ref=self.save();a,meta=R.resolve('thread','task',{k:ref[k] for k in ('id','version')},{'n':4})
        b,_=R.resolve('thread','task',{k:ref[k] for k in ('id','version')},{'n':5})
        self.assertNotEqual(W.digest(a.encode()),W.digest(b.encode()))
        self.assertEqual(len(meta['libraryVersion']),64)
        from types import SimpleNamespace
        with patch.object(R,'LIBRARY',SimpleNamespace(read_text=lambda **kw:R.__file__+'\n# changed helper')):
            changed,other=R.resolve('thread','task',{k:ref[k] for k in ('id','version')})
        self.assertNotEqual(meta['libraryVersion'],other['libraryVersion']);self.assertNotEqual(a,changed)
        self.assertEqual(self.execute(ref,{'n':5})[1]['status'],'failed')

    def test_preparation_reused_but_process_state_is_fresh(self):
        prepared=self.root/'environment';prepared.mkdir()
        ref=self.save('from modot_testkit import case\nfolder,new=case.prepared("tools")\nif new:\n    (folder/"ready").write_text("once")\nassert (folder/"ready").read_text()=="once"\nprint("CREATED",new)')
        first=self.execute(ref,env={'MODOT_TEST_ENV':str(prepared)})
        second=self.execute(ref,env={'MODOT_TEST_ENV':str(prepared)})
        self.assertIn('CREATED True',first[0].stdout);self.assertIn('CREATED False',second[0].stdout)
        self.assertEqual(second[1]['status'],'passed')

    def test_print_failure_blocker_and_child_error_are_distinct(self):
        examples=[('print("hello")','unasserted'),('assert False, "REAL_FAILURE"','failed'),
                  ('import missing_workroom_dependency','preparation_failed'),
                  ('from modot_testkit import case\ncase.blocked("database unavailable")','blocked'),
                  ('from modot_testkit import case\ncase.command(["python","-c","raise SystemExit(3)"])','failed')]
        for script,status in examples:
            with self.subTest(status=status):self.assertEqual(self.execute(self.save(script))[1]['status'],status)

    def test_files_links_and_old_material_survive_environment_removal(self):
        ref=self.save('from modot_testkit import case\nassert case.links(case.path("page.html")) == ["next.html"]',files={'page.html':'<a href="next.html">next</a>'})
        self.assertEqual(self.execute(ref)[1]['status'],'passed')
        self.assertEqual(self.execute(ref)[1]['status'],'passed')

    def test_source_files_preserve_crlf_quotes_and_unicode_when_read_back(self):
        text = 'value = "引号\\n😀"\r\nnext_line = 2\n'
        ref = self.save('from modot_testkit import case\nassert case.read("input.py")==params["expected"]',
                        files={'input.py':text})
        execution = self.execute(ref, {'expected':text})
        self.assertEqual(execution[1]['status'], 'passed', execution[0].stdout + execution[0].stderr)

    def test_bad_paths_and_references_rejected(self):
        for path in ['../x','/absolute','C:/x','a\\b','x.']:
            with self.subTest(path=path),self.assertRaises(W.Problem):self.save(files={path:'bad'})
        ref=self.save()
        for version in [None,'../escape','latest']:
            with self.assertRaises(W.Problem):R.resolve('thread','task',dict(id=ref['id'],version=version))

    def test_catalog_is_small_metadata_and_has_two_real_sources(self):
        ref=self.save();catalog=R.manage('thread','task')['scenarios']
        self.assertEqual({x['source'] for x in catalog},{'builtin','task'})
        self.assertTrue(all('script' not in x and 'files' not in x for x in catalog))
        self.assertEqual(len(catalog), len(R.builtins()) + 1)

    def test_command_adapter_uses_same_report(self):
        ref=R.manage('thread','task','save',definition=dict(name='command',runner='command',argv=['python','-c','raise SystemExit(7)']))
        self.assertEqual(self.execute(ref)[1]['status'],'failed')
        negative=self.save('from modot_testkit import case\nr=case.command(["python","-c","raise SystemExit(2)"], expected_exit=2)\nassert r.returncode==2')
        self.assertEqual(self.execute(negative)[1]['status'],'passed')

    def test_material_resolution_does_not_add_git_or_source_copy(self):
        ref=self.save()
        with patch.object(W,'safe_git',side_effect=AssertionError('unexpected Git')), \
             patch('loop.safe_executor._copy',side_effect=AssertionError('unexpected source copy')):
            one,_=R.resolve('thread','task',{k:ref[k] for k in ('id','version')})
            two,_=R.resolve('thread','task',{k:ref[k] for k in ('id','version')})
        self.assertEqual(one,two)

    def test_invalid_parameters_and_case_collisions_are_rejected(self):
        ref=self.save()
        for value in [False,0,[],"text"]:
            with self.assertRaises(W.Problem):R.resolve('thread','task',{k:ref[k] for k in ('id','version')},value)
        with self.assertRaises(W.Problem):self.save(files={'A.py':'one','a.py':'two'})

    def test_model_receipt_is_small_without_rewriting_evidence(self):
        from copy import deepcopy
        from loop.executor_core import ExecutorCore
        report=dict(status='failed',scenario={'id':'scene'},assertions=[dict(name=str(i),passed=True) for i in range(200)]+[dict(name='REAL_FAILURE',passed=False)])
        original=dict(workroom=report,process=dict(id='process',retainedOutput=dict(workroom=report)),diagnostics={'counts':{}})
        before=deepcopy(original)
        view=ExecutorCore.model_result(None,'run_project_check',original)
        self.assertEqual(view['workroom']['assertionCounts'],dict(passed=200,failed=1))
        self.assertEqual(view['workroom']['failedAssertions'][0]['name'],'REAL_FAILURE')
        self.assertNotIn('retainedOutput',view['process']);self.assertNotIn('assertions',view['workroom'])
        self.assertEqual(original,before)

    def test_malformed_extension_report_is_not_accepted(self):
        target=self.root/'report';(target/'.harness-check').mkdir(parents=True)
        file=target/'.harness-check/workroom.json'
        file.write_text(json.dumps(dict(format=1,status='passed',assertions='not a report',commands=0)))
        with self.assertRaises(ValueError):R.collect(target)


from tools.test_l0_tool_slimming import ToolSlimmingTests
from loop import code_service as C
from loop.tools import set_call, reset_call


class WorkroomIntegration(ToolSlimmingTests):
    def test_scene_runs_through_existing_check_entry(self):
        import uuid
        ref=R.manage(self.t['id'],'room-task','save',definition=dict(name='current-source',script='from calc import add\nassert add(2,3)==5'))
        reference={k:ref[k] for k in ('id','version')}
        staged=[]
        def launch(ws,argv,**kwargs):
            stage=Path(tempfile.mkdtemp(dir=self.root));(stage/'calc.py').write_bytes((self.code/'calc.py').read_bytes())
            kwargs['stage_material'](stage)
            p=subprocess.run([sys.executable,str(stage/'.harness-check/input.py')],cwd=stage,
                env=dict(os.environ,PYTHONPATH=str(stage)),capture_output=True,text=True,encoding='utf8')
            kept=kwargs['retain_output'](stage)
            staged.append(dict(id=uuid.uuid4().hex,state='completed' if p.returncode==0 else 'failed',
                               exitCode=p.returncode,retainedOutput=kept))
            return staged[-1]
        def check():
            token=set_call(dict(sessionId=self.t['id'],runId='a'*32,actionId=uuid.uuid4().hex,
                                role='executor',nativeExecutor=True,logicalTaskId='room-task'))
            try:return C.invoke(self.execution_root,'check',self.r['id'],scenario=reference)
            finally:reset_call(token)
        with patch.object(W,'launch',side_effect=launch),patch.object(W,'process_record',side_effect=lambda ident:staged[-1]), \
             patch.object(C,'output_page',side_effect=lambda *a:dict(process=staged[-1],text='')), \
             patch.object(C,'check_diagnostics',return_value=dict(counts={},environmentBlockers=[],failedCases=[],keyErrors=[])):
            failed=check();self.assertFalse(failed['ok'],failed);self.assertEqual(failed['workroom']['status'],'failed')
            (self.code/'calc.py').write_text('def add(a,b):\n    return a+b\n# USER_NOTE\n',encoding='utf8')
            passed=check();self.assertTrue(passed['ok'],passed)
            self.assertNotEqual(failed['verification']['revision'],passed['verification']['revision'])
            self.assertEqual(len(staged),2)
            self.assertIn('USER_NOTE',(self.code/'calc.py').read_text())
            empty=R.manage(self.t['id'],'room-task','save',definition=dict(name='print',script='print("1 passed")'))
            reference.update({k:empty[k] for k in ('id','version')})
            unknown=check();self.assertFalse(unknown['ok']);self.assertEqual(unknown['assessment']['kind'],'unconfirmed')

    def test_human_material_route_shares_task_store(self):
        from loop.filelock import atomic_json
        atomic_json(self.root/self.t['id']/'session.json',dict(taskInput=dict(id='room-task')))
        status,value=self.call('POST','/'+self.t['id']+'/test-workroom',dict(operation='save',definition=dict(name='human',script='assert True')))
        self.assertEqual(status,200,value)
        self.assertEqual(R.manage(self.t['id'],'room-task','read',value['id'],value['version'])['definition']['name'],'human')


if __name__=='__main__':unittest.main()
