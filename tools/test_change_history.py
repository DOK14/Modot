"""Retained source bytes survive commits, later edits and revoked grants."""
import unittest
import uuid
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as A
from loop import change_history as H, workbench as W


class ChangeHistoryTests(ConversationFixture, unittest.TestCase):
    setup_code=A.AgentCodeTests.setup_code
    grant=A.AgentCodeTests.grant
    run_tool=A.AgentCodeTests.run_tool

    def test_metadata_capacity_uses_database_pages_and_keeps_reserve(self):
        with H.database() as db, patch.object(H,'MAX_METADATA_BYTES',0):
            with self.assertRaises(W.Problem) as caught: H.metadata_capacity(db)
        self.assertEqual(caught.exception.code,'history_capacity')

    def prepare(self):
        path=self.setup_code()
        W.safe_git(self.ws,['switch','-c','agent/history'])
        operation=dict(id=uuid.uuid4().hex,operation='write',source=dict(actionId='action',runId='run'),target=dict(relative_path='calc.py'))
        cid=H.prepare(self.t['id'],self.r,self.ws,operation)
        return path,cid

    def test_before_after_survive_commit_and_later_file_edits(self):
        path,cid=self.prepare()
        old=W.file_read(self.ws,'calc.py')
        W.save_file(self.ws,dict(path='calc.py',text='def add(a,b):\n    return a+b\n',expectedRevision=old['revision']))
        sealed=H.finish(self.t['id'],cid,self.ws)
        revision=sealed['revision']
        first=H.file_page(self.t['id'],cid,0,revision)
        self.assertIn('-    return a-b',first['text'])
        self.assertIn('+    return a+b',first['text'])
        W.safe_git(self.ws,['add','.']);W.safe_git(self.ws,['commit','-m','commit completed work'])
        (path/'calc.py').write_text('external later change\n')
        self.assertEqual(H.file_page(self.t['id'],cid,0,revision),first)
        with self.assertRaises(W.Problem): H.finish(self.t['id'],cid,self.ws)
        self.assertEqual(H.detail(self.t['id'],cid)['revision'],revision)

    def test_prepared_without_after_is_unknown_and_cannot_be_read_as_success(self):
        _,cid=self.prepare()
        row=H.detail(self.t['id'],cid)
        self.assertEqual(row['state'],'prepared')
        self.assertIsNone(row['after'])
        with self.assertRaises(W.Problem): H.file_page(self.t['id'],cid,0,'missing')

    def test_resource_revocation_denies_historical_contents_and_wrong_owner(self):
        path,cid=self.prepare()
        (path/'calc.py').write_text('changed\n')
        row=H.finish(self.t['id'],cid,self.ws)
        _,other=self.call('POST')
        with self.assertRaises(W.Problem): H.detail(other['id'],cid)
        self.grant(permission='none',confirm=True)
        with self.assertRaises(W.Problem): H.file_page(self.t['id'],cid,0,row['revision'])
        self.assertEqual(H.listing(self.t['id'])['changes'][0]['access'],'denied')

    def test_large_diff_and_whole_files_are_fully_pageable(self):
        path,cid=self.prepare()
        text=''.join('line '+str(i)+'\n' for i in range(2000))
        (path/'calc.py').write_text(text,encoding='utf8')
        expected=(path/'calc.py').read_bytes().decode('utf8')
        row=H.finish(self.t['id'],cid,self.ws)
        chunks=[];after=0
        while True:
            page=H.file_page(self.t['id'],cid,0,row['revision'],after=after)
            chunks.append(page['text']);after=page['next']
            if not page['hasMore']:break
        self.assertIn('+line 1999',''.join(chunks))
        chunks=[];after=0
        while True:
            page=H.file_page(self.t['id'],cid,0,row['revision'],'after',after)
            chunks.append(page['text']);after=page['next']
            if not page['hasMore']:break
        self.assertTrue(''.join(chunks)==expected, 'Full archived text must preserve actual file line endings')

    def test_tampered_blob_and_capacity_are_explicit(self):
        path,cid=self.prepare()
        (path/'calc.py').write_text('changed\n')
        row=H.finish(self.t['id'],cid,self.ws)
        H.object_path(row['files'][0]['after']['hash']).write_bytes(b'tampered')
        with self.assertRaises(W.Problem) as caught: H.file_page(self.t['id'],cid,0,row['revision'])
        self.assertEqual(caught.exception.code,'history_changed')
        with H.database() as db, patch.object(H,'MAX_FILES',0):
            with self.assertRaises(W.Problem): H.snapshot(db,self.ws)

    def test_real_agent_write_routes_bind_exact_versions_and_fail_without_replay(self):
        path=self.setup_code()
        W.safe_git(self.ws,['switch','-c','agent/history'])
        before=W.file_read(self.ws,'calc.py')
        args=dict(resource_id=self.r['id'],relative_path='calc.py',text='++i',expected_revision=before['revision'])
        with patch.object(H,'prepare',side_effect=OSError('fixture disk failure')):
            self.run_tool('write_project_file',args)
        self.assertEqual((path/'calc.py').read_bytes().decode('utf8'),before['text'])
        self.run_tool('write_project_file',args)
        operations=self.call('GET','/'+self.t['id']+'/code-operations')[1]['operations']
        change_id=operations[-1]['result']['changeId']
        row=self.call('GET','/'+self.t['id']+'/changes/'+change_id)[1]
        self.assertEqual(row['files'][0]['attribution'],'verified_file_write')
        status,page=W.handle('GET','/api/v2/conversations/threads/'+self.t['id']+'/changes/'+change_id+'/files/0',dict(revision=[row['revision']]),{},self.sv)
        self.assertEqual(status,200)
        self.assertEqual(page['additions'],1)
        self.assertIn('\\ No newline at end of file',page['text'])
        self.assertIn('+\x2b\x2bi\n',page['text'])
        args.update(text='write completed, receipt unavailable',expected_revision=W.file_read(self.ws,'calc.py')['revision'])
        with patch.object(H,'finish',side_effect=OSError('fixture receipt failure')):
            self.run_tool('write_project_file',args)
        self.assertIn('receipt unavailable',(path/'calc.py').read_text())
        operation=self.call('GET','/'+self.t['id']+'/code-operations')[1]['operations'][-1]
        self.assertEqual(operation['state'],'unknown')
        self.assertEqual(H.detail(self.t['id'],operation['result']['changeId'])['state'],'prepared')


if __name__=='__main__':unittest.main()
