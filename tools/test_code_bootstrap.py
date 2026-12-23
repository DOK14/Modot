"""New projects get a review baseline without committing existing user files."""
import unittest
from unittest.mock import patch
from pathlib import Path
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as A
from loop import workbench as W,projects,code_service as C
from loop.tools import set_call,reset_call


class BootstrapTests(ConversationFixture,unittest.TestCase):
    setup_code=A.AgentCodeTests.setup_code
    grant=A.AgentCodeTests.grant
    def setup_blank(self,unborn=False):
        self.setup_code();self.blank=self.root/'new-project';self.blank.mkdir()
        (self.blank/'note.txt').write_bytes(b'existing user source\r\n')
        (self.blank/'private.env').write_bytes(b'fixture content must remain uncommitted')
        _,self.r=W.handle('POST',f'/api/v2/projects/{self.p["id"]}/resources',{},dict(path=str(self.blank),kind='code'),self.sv)
        self.grant(permission='read',write=True,execute=True,confirm=True)
        projects.set_scope(self.t['id'],dict(projectId=self.p['id'],resourceIds=[self.r['id']]),self.sv);projects.snapshot(self.t['id'])
        self.blank_ws=W.register(str(self.blank))
        if unborn:
            W.safe_git(self.blank_ws,['init','-b','main']);W.safe_git(self.blank_ws,['add','note.txt'])
        token=set_call(dict(sessionId=self.t['id'],runId='bootstrap',actionId='initialize',tool='initialize_code_project'))
        self.addCleanup(reset_call,token)
    def initialize(self):
        return C.invoke(self.execution_root,'initialize',self.r['id'],branch='agent/new-project',expected_revision=W.current_revision(self.blank_ws))
    def test_new_directory_preserves_bytes_and_excludes_files_from_empty_baseline(self):
        self.setup_blank();before={p.name:p.read_bytes() for p in self.blank.iterdir()}
        result=self.initialize();self.assertTrue(result['ok'],result)
        self.assertEqual(result['git']['branch'],'agent/new-project')
        self.assertEqual(W.safe_git(self.blank_ws,['ls-tree','--name-only','HEAD']).stdout,b'')
        self.assertEqual(before,{name:(self.blank/name).read_bytes() for name in before})
        self.assertEqual(W.safe_git(self.blank_ws,['ls-files']).stdout,b'')
        self.assertFalse(self.initialize()['ok'],'Existing history must not be reinitialized')
        head=W.git_status(self.blank_ws)['head']
        result=C.invoke(self.execution_root,'write',self.r['id'],relative_path='new.py',text='VALUE = 7\n',create=True)
        self.assertTrue(result['ok'],result)
        self.assertEqual(W.git_status(self.blank_ws)['head'],head)
        from loop import change_history as H
        paths=[f['path'] for f in H.detail(self.t['id'],result['changeId'])['files']]
        self.assertEqual(paths,['new.py'],'Existing dirty files are baseline, not Agent contribution')
    def test_unborn_repository_preserves_the_original_staging_index(self):
        self.setup_blank(unborn=True);index=(self.blank/'.git/index').read_bytes()
        self.assertIsNone(W.git_status(self.blank_ws)['head'])
        result=self.initialize();self.assertTrue(result['ok'],result)
        self.assertEqual((self.blank/'.git/index').read_bytes(),index)
        self.assertEqual(W.safe_git(self.blank_ws,['ls-tree','HEAD']).stdout,b'')
        self.assertEqual(W.safe_git(self.blank_ws,['ls-files']).stdout,b'note.txt\n')
    def test_revocation_and_partial_failure_never_overwrite_sources_or_replay(self):
        self.setup_blank();self.grant(permission='none')
        self.assertFalse(self.initialize()['ok']);self.assertFalse((self.blank/'.git').exists())
        self.grant(permission='read',write=True,execute=True,confirm=True);projects.snapshot(self.t['id'])
        original=W.safe_git
        def fail_ref(ws,args,**kwargs):
            if args[0]=='update-ref':raise W.Problem('fixture','ref failure',409)
            return original(ws,args,**kwargs)
        with patch.object(W,'safe_git',side_effect=fail_ref):result=self.initialize()
        self.assertFalse(result['ok']);self.assertEqual(result['state'],'unknown')
        self.assertEqual(C.operation(self.t['id'],result['operationId'])['state'],'unknown')
        self.assertEqual((self.blank/'note.txt').read_bytes(),b'existing user source\r\n')
        self.assertIsNone(W.git_status(self.blank_ws)['head'])
        self.assertEqual(self.initialize()['operationId'],result['operationId'],'Unknown initialization is not replayed')


if __name__=='__main__':unittest.main()
