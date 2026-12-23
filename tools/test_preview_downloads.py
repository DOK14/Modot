"""Real retained bytes and manual-save receipts, without an OS dialog."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import downloads as D, workbench as W


class PreviewDownloadTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.output = tempfile.TemporaryDirectory(dir=self.root.parent)
        self.addCleanup(self.output.cleanup)
        self.target = Path(self.output.name)/'tasks.csv'
        self.app = dict(resourceId='r',revision='revision',url='http://127.0.0.1:12345/',state='ready')
        authority = patch.object(D,'authority',return_value=self.app)
        authority.start();self.addCleanup(authority.stop)

    def received(self, data=b'title,status\nexample,done\n'):
        result=D.begin('conversation','preview',dict(fileName='download.pending',ownerPid=os.getpid()))
        ident=result['download']['id'];Path(result['stagingPath']).write_bytes(data)
        D.update('conversation','preview',ident,'seal',dict(ownerPid=os.getpid(),fileName='tasks.csv'))
        return ident

    def save(self,ident):
        return D.update('conversation','preview',ident,'save',dict(ownerPid=os.getpid(),destination=str(self.target)))

    def test_complete_save_receipt_is_idempotent_and_keeps_exact_bytes(self):
        ident=self.received();receipt=self.save(ident)
        self.assertEqual(receipt['state'],'saved')
        self.assertEqual(receipt['actor'],'human')
        self.assertEqual(W.digest(self.target.read_bytes()),receipt['hash'])
        self.assertEqual(self.save(ident),receipt)
        row=D.listing('conversation','preview')['downloads'][0]
        self.assertNotIn('ownerPid',row)
        self.assertNotIn('ownerIdentity',row)

    def test_existing_file_and_changed_staging_are_never_overwritten(self):
        ident=self.received();self.target.write_bytes(b'user original')
        with self.assertRaises(W.Problem) as failure:self.save(ident)
        self.assertEqual(failure.exception.code,'destination_exists')
        self.assertEqual(self.target.read_bytes(),b'user original')
        _,stage=D.paths(ident);stage.write_bytes(b'changed')
        with self.assertRaises(W.Problem) as failure:self.save(ident)
        self.assertEqual(failure.exception.code,'download_changed')
        self.assertEqual(self.target.read_bytes(),b'user original')

    def test_revocation_and_writer_conflict_prevent_new_save(self):
        ident=self.received()
        with patch.object(D,'authority',side_effect=W.Problem('scope_revoked','revoked',403)):
            with self.assertRaises(W.Problem):self.save(ident)
        self.assertFalse(self.target.exists())
        with patch.object(W,'guard_workspace_writer',side_effect=W.Problem('writer_busy','busy',409)):
            with self.assertRaises(W.Problem):self.save(ident)
        self.assertFalse(self.target.exists())

    def test_cancel_and_oversize_do_not_create_destination(self):
        ident=self.received()
        result=D.update('conversation','preview',ident,'cancel',dict(ownerPid=os.getpid()))
        self.assertEqual(result['state'],'cancelled')
        self.assertFalse(D.paths(ident)[1].exists())
        with self.assertRaises(W.Problem):self.save(ident)
        result=D.begin('conversation','preview',dict(fileName='tasks.csv',ownerPid=os.getpid()))
        with Path(result['stagingPath']).open('wb') as handle:handle.truncate(D.MAX_FILE+1)
        with self.assertRaises(W.Problem):
            D.update('conversation','preview',result['download']['id'],'seal',dict(ownerPid=os.getpid()))
        self.assertFalse(self.target.exists())

    def test_lost_receipt_after_effect_is_unknown_and_never_replayed(self):
        ident=self.received();original=D.atomic_json
        def fail_saved(path,value):
            if value.get('state')=='saved':raise OSError('fixture receipt disk failure')
            return original(path,value)
        with patch.object(D,'atomic_json',side_effect=fail_saved):
            with self.assertRaises(OSError):self.save(ident)
        self.assertTrue(self.target.exists())
        self.assertEqual(D.load(ident,'conversation','preview')[0]['state'],'unknown')
        with self.assertRaises(W.Problem):self.save(ident)

    def test_expired_source_before_seal_and_wrong_controller_are_rejected(self):
        result=D.begin('conversation','preview',dict(fileName='tasks.csv',ownerPid=os.getpid()))
        ident=result['download']['id']
        with patch.object(D,'authority',side_effect=W.Problem('preview_unavailable','expired',409)):
            with self.assertRaises(W.Problem):
                D.update('conversation','preview',ident,'seal',dict(ownerPid=os.getpid()))
        with self.assertRaises(W.Problem):
            D.update('conversation','preview',ident,'cancel',dict(ownerPid=os.getpid()+1))
        self.assertFalse(self.target.exists())


if __name__=='__main__':unittest.main()
