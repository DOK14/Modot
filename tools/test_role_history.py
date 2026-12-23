import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from loop import execution_completion as F
from loop.workbench import Problem


class EntryTests(unittest.TestCase):
    def test_real_module_and_runpy_entries_have_the_same_test_selection(self):
        wrapper="import sys,os,runpy;sys.path.insert(0,os.path.abspath('tests'));sys.argv=['runtests','constraints','--parallel','1'];runpy.run_path(os.path.join('tests','runtests.py'),run_name='__main__')"
        direct=F._selectors(['python','tests/runtests.py','constraints','--parallel','1'])
        self.assertEqual(F._selectors(['python','-m','tests.runtests','constraints','--parallel','1']),direct)
        self.assertEqual(F._selectors(['python','-c',wrapper]),direct)
        self.assertNotEqual(F._selectors(['python','tests/runtests.py','validation']),direct)
        self.assertNotEqual(F._selectors(['python','tests/runtests.py','constraints','--settings','other']),direct)
        self.assertIsNone(F._selectors(['python','-c',wrapper+';print("fake success")']))
        self.assertIsNone(F._selectors(['python','other/tests/runtests.py','constraints']))
        self.assertIsNone(F._selectors(['python','tests/runtests.py','constraints','--exclude-tag=regression']))

    def test_real_receipts_close_only_equivalent_environment_blocker(self):
        from loop import code_service as C
        from loop.executor_core import ExecutorCore

        with tempfile.TemporaryDirectory() as directory, \
                patch('loop.workbench.P.data_root', return_value=Path(directory) / 'data'), \
                patch.object(C, 'context_resource', return_value=(dict(id='thread'), None, {}, None)), \
                patch('loop.workbench.current_revision', return_value='v2') as revision:
            session = SimpleNamespace(dir=Path(directory)/'thread', run_id='a'*32, task_input=dict(id='task'),
                                      load=lambda: {}, save=lambda **kwargs: None)
            owner = ExecutorCore(session, Path(directory))
            owner.state['issues']['issue'] = dict(latestActionId='failed', state='investigating')
            wrapper="import sys,os,runpy;sys.path.insert(0,os.path.abspath('tests'));sys.argv=['runtests','constraints'];runpy.run_path('tests/runtests.py',run_name='__main__')"
            for action,argv,status in [('failed',['python','-m','tests.runtests','constraints'],'failed'),('passed',['python','-c',wrapper],'passed')]:
                owner.state['checks'][action] = dict(resourceId='code', runId=session.run_id)
                C.record('thread',dict(id=action,operation='check',resourceId='code',workspaceId='w',beforeRevision='v2',state='completed',
                    source=dict(runId=owner.session.run_id,role='executor',actionId=action),
                    target=dict(argv=argv,environment=C.check_environment()),result=dict(environmentBlocker='missing_dependency' if status=='failed' else None,
                    verification=dict(status=status,revision='v2'))))
            self.assertTrue(owner.replace_entry('failed','passed','相同测试，仅修正入口')['originalFailureRetained'])
            self.assertEqual(owner.state['issues']['issue']['state'],'closed')
            failed=C.operation('thread','failed')
            self.assertEqual(failed['result']['verification']['status'],'failed')
            self.assertEqual(failed['entryReplacement']['actionId'],'passed')
            failed['result']['diagnostics']=dict(failedCases=['AssertionError'])
            with C.database() as db:db.execute('UPDATE operations SET data=? WHERE id=?',(json.dumps(failed),'failed'))
            with self.assertRaises(Problem):owner.replace_entry('failed','passed','不能掩盖断言失败')
            failed['result']['diagnostics']={}
            with C.database() as db:db.execute('UPDATE operations SET data=? WHERE id=?',(json.dumps(failed),'failed'))
            revision.return_value = 'v3'
            with self.assertRaises(Problem):owner.replace_entry('failed','passed','不能跨版本替代')


if __name__=='__main__':unittest.main()
