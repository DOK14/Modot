"""Real snapshot/copy seams and native reference schemas, no model network."""
from contextlib import nullcontext
from pathlib import Path
import os,tempfile,time,unittest
from unittest.mock import patch
from loop import snapshot as snapshots,safe_executor as safe,directory_changes as journal
from tools import test_l0_contract_notes as fixtures

class SnapshotScope(unittest.TestCase):
    def test_excluded_root_is_not_traversed(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'runs'/'private';root.mkdir(parents=True)
            with patch.object(Path,'rglob',side_effect=AssertionError('excluded root traversed')):
                self.assertEqual(snapshots._walk_files(root,set(),[Path(d)/'runs']),[])

    def test_real_workspace_changes_remain_visible(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d)/'project';root.mkdir();session=Path(d)/'runs'/'a'
            (root/'change.txt').write_text('before');(root/'remove.txt').write_text('before')
            self.assertTrue(snapshots.baseline(root,session)['ok'])
            (root/'change.txt').write_text('after');(root/'remove.txt').unlink();(root/'new.txt').write_text('new')
            out=snapshots.changes(root,session)
            self.assertEqual([r['path']for r in out['changed']],['change.txt'])
            self.assertEqual([r['path']for r in out['added']],['new.txt'])
            self.assertEqual([r['path']for r in out['removed']],['remove.txt'])

@unittest.skipUnless(os.name=='nt','Windows journal')
class WritableCopy(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)/'source';self.target=Path(self.tmp.name)/'copy'
        self.root.mkdir();self.target.mkdir();self.lease=dict(reused=False)
        (self.root/'api.py').write_text('original');(self.root/'stable.txt').write_text('unchanged')
        self.acl=patch.object(safe,'_acl');self.acl.start();self.addCleanup(self.acl.stop)
    def prepare(self,revision='one',readonly=False):
        return safe._prepare_source(self.root,self.target,self.lease,source_revision=revision if readonly else None,readonly_source=readonly,
            trusted_source=True,populate_workspace=None,source_guard=nullcontext,validate=lambda:None,verify_copy=lambda p:None,sid='fixture')
    def test_writable_restore_does_not_recopy_unchanged_source(self):
        self.prepare();self.lease['reused']=True
        (self.target/'api.py').write_text('probe');(self.target/'stable.txt').unlink()
        (self.target/'newdir').mkdir();(self.target/'newdir'/'probe.py').write_text('temp')
        (self.root/'untouched.txt').write_text('next source');self.prepare('two')
        self.assertEqual((self.target/'api.py').read_text(),'original')
        self.assertEqual((self.target/'stable.txt').read_text(),'unchanged');self.assertFalse((self.target/'newdir').exists())
        self.assertEqual((self.target/'untouched.txt').read_text(),'next source')
        copied=[];copy=safe.shutil.copyfile
        with patch.object(safe.shutil,'copyfile',side_effect=lambda a,b,*args,**kw:(copied.append(Path(a).name),copy(a,b,*args,**kw))[1]):self.prepare('two')
        self.assertNotIn('untouched.txt',copied,'clean files were copied again')
        self.assertEqual((self.root/'api.py').read_text(),'original')
    def test_unknown_target_journal_rebuilds_instead_of_trusting_dirty_copy(self):
        self.prepare();self.lease['reused']=True;(self.target/'api.py').write_text('dirty')
        actual=journal.changes
        def unknown(path,cursor=None):
            result=actual(path,cursor)
            return (result[0],None) if Path(path)==self.target else result
        with patch.object(journal,'changes',side_effect=unknown):self.prepare()
        self.assertEqual((self.target/'api.py').read_text(),'original')
    def test_mode_switch_never_inherits_writable_diagnostics(self):
        self.prepare();self.lease['reused']=True;(self.target/'api.py').write_text('dirty')
        self.prepare(readonly=True);self.assertEqual((self.target/'api.py').read_text(),'original')
        self.prepare(readonly=False);self.assertEqual((self.target/'api.py').read_text(),'original')

    def test_generated_cache_and_type_changes_are_restored(self):
        self.prepare();self.lease['reused']=True
        (self.target/'__pycache__').mkdir();(self.target/'__pycache__'/'api.pyc').write_bytes(b'old')
        (self.target/'api.py').unlink();(self.target/'api.py').mkdir()
        (self.target/'api.py'/'probe.txt').write_text('temporary directory')
        (self.root/'stable.txt').unlink();(self.root/'stable.txt').mkdir()
        (self.root/'stable.txt'/'nested.txt').write_text('new source type')
        # Let the asynchronous OS notification include the completed write;
        # preparation must still reject writes that arrive during copying.
        until=time.monotonic()+2
        while 'stable.txt/nested.txt' not in (journal.changes(self.root,self.lease['writableState']['cursor'])[1] or set()):
            self.assertLess(time.monotonic(),until);time.sleep(.001)
        from loop import workbench as W
        try:self.prepare('two')
        except W.Problem as error:
            # NTFS can post the parent-directory write after the child's
            # creation. Keep the source-change rejection and retry cleanly.
            self.assertEqual(error.code,'cache_changed');self.prepare('two')
        self.assertFalse((self.target/'__pycache__').exists())
        self.assertEqual((self.target/'api.py').read_text(),'original')
        self.assertEqual((self.target/'stable.txt'/'nested.txt').read_text(),'new source type')

    def test_redirected_dirty_file_is_rejected_without_touching_outside(self):
        self.prepare();self.lease['reused']=True
        outside=Path(self.tmp.name)/'outside.txt';outside.write_text('user data')
        (self.target/'api.py').unlink();os.link(outside,self.target/'api.py')
        from loop import workbench as W
        with self.assertRaises(W.Problem):self.prepare()
        self.assertEqual(outside.read_text(),'user data')
        self.assertNotIn('writableState',self.lease)

    def test_restart_and_failed_preparation_do_not_trust_old_writable_state(self):
        self.prepare();(self.target/'api.py').write_text('dirty')
        self.lease={'reused':True};self.prepare()
        self.assertEqual((self.target/'api.py').read_text(),'original')
        with self.assertRaises(RuntimeError):
            safe._prepare_source(self.root,self.target,self.lease,source_revision='one',readonly_source=False,
                trusted_source=True,populate_workspace=None,source_guard=nullcontext,validate=lambda:None,
                verify_copy=lambda p:(_ for _ in ()).throw(RuntimeError('staging failed')),sid='fixture')
        self.assertNotIn('writableState',self.lease)

class ReferenceTools(unittest.TestCase):
    def setUp(self):
        self.fixture=fixtures.ContractNotes();self.fixture.setUp();self.addCleanup(self.fixture.doCleanups)
    def test_recovery_tools_share_operation_id_parameter(self):
        for name in ('undo_own_project_write','prepare_file_restoration'):
            tool=self.fixture.reg.get(name)
            self.assertIn('operation_id',tool.parameters['properties'])
            self.assertNotIn('source_operation_id',tool.parameters['properties'])
    def test_unknown_operation_does_not_claim_foreign_ownership(self):
        from loop import code_service as C,workbench as W
        with self.assertRaises(W.Problem)as result:C.operation(self.fixture.t['id'],'unknown')
        self.assertIn('operationId',str(result.exception));self.assertNotIn('不属于',str(result.exception))

if __name__=='__main__':unittest.main(verbosity=2)
