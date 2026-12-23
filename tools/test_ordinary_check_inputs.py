"""Regression for a managed dialogue sharing a directory with user inputs."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop import check_sessions, conversation_record as record, directory_changes, workbench as W
from loop.filelock import FileLock, atomic_json
from loop.session import Session
from tools.test_conversations import ConversationFixture


@unittest.skipUnless(os.name == 'nt', 'ordinary directory observations use Windows change notifications')
class CheckInputs(unittest.TestCase):
    def test_check_versions_follow_only_the_selected_inputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            folder = base / 'work'
            folder.mkdir()
            directory = base / 'session'
            directory.mkdir()
            bound = {'resourceId': 'files', 'root': str(folder)}
            ws = dict(path=str(folder), recordBinding=(directory, bound))
            business = folder / 'input.csv'
            business.write_bytes(b'12')
            name = '会话记录 (2).md'
            user_file = folder / '会话记录.md'
            user_file.write_bytes(b'user')
            def publish(raw):
                stage = folder / '.modot-record-test.tmp'
                stage.write_bytes(raw)
                stage.replace(folder / name)
                atomic_json(directory / record.STATE, dict(binding=bound,
                    rootIdentity=[folder.stat().st_dev, folder.stat().st_ino],
                    owner='a'*32, relativePath=name, fileStamp=record._file_stamp(folder/name),
                    syncedRevision=W.digest(raw)))
            def preparing(include=False):
                # Admission should be cheap even on a cold folder. The full
                # fingerprint is independently verified below and by the worker.
                with patch.object(W, 'check_source_state', side_effect=AssertionError('foreground source scan')):
                    return check_sessions._preparation_source(ws, {'include_conversation_record': include})
            admission = preparing()
            self.assertIsNotNone(admission)
            before = W.check_source_state(ws)['revision']
            publish(b'first')
            first = W.check_source_state(ws)
            self.assertEqual(preparing(), admission)
            first_inclusive = preparing(True)
            publish(b'second')
            second = W.check_source_state(ws)
            self.assertEqual(preparing(), admission)
            self.assertNotEqual(preparing(True), first_inclusive)
            with FileLock(directory / record.PUBLICATION_LOCK):
                with self.assertRaises(TimeoutError):
                    preparing()
            self.assertEqual(before, first['revision'])
            self.assertEqual(first['revision'], second['revision'])
            self.assertNotEqual(first['recordRevision'], second['recordRevision'])
            user_file.write_bytes(b'USER')
            self.assertNotEqual(preparing(), admission)
            self.assertNotEqual(second['revision'], W.check_source_state(ws)['revision'])
            stamp = W.check_source_state(ws)['revision']
            admission = preparing()
            info = (folder/name).stat()
            (folder/name).write_bytes(b'manual')
            os.utime(folder/name, ns=(info.st_atime_ns, info.st_mtime_ns))
            self.assertNotEqual(stamp, W.check_source_state(ws)['revision'])
            self.assertNotEqual(preparing(), admission)
            stamp = W.check_source_state(ws)['revision']
            business.write_bytes(b'21')
            self.assertNotEqual(stamp, W.check_source_state(ws)['revision'])

    def test_user_temporary_names_and_lost_notifications_reopen_preparation(self):
        # A staged name is only transient when it was absent at both observations.
        w = dict(serial=2, sequence=0, floor=0, entries=[])
        def observed():
            return directory_changes._projected_generation(w, 'session', frozenset({'会话记录.md'}))
        before = observed()
        name = '.modot-record-user.tmp'
        w.update(sequence=1, entries=[(1, name, 1)])
        created = observed()
        self.assertNotEqual(created, before)
        w.update(sequence=2, entries=[(2, name, 2)])
        removed = observed()
        self.assertNotEqual(removed, created)
        w.update(sequence=3, entries=[(3, name, 1), (3, name, 4), (3, '会话记录.md', 5)])
        self.assertEqual(observed(), removed)
        w.update(sequence=4, floor=4, entries=[])
        self.assertNotEqual(observed(), removed)


class PublicationTests(ConversationFixture, unittest.TestCase):
    def test_late_sync_never_creates_a_directory_for_an_unbound_session(self):
        _, thread = self.call('POST', body={'projectId': None, 'workFolder': False})
        directory = self.root / 'removed-run' / thread['id']
        record._sync(directory)
        self.assertFalse(directory.exists())
        directory.mkdir(parents=True)
        record._sync(directory)
        self.assertEqual(list(directory.iterdir()), [])

    def test_busy_copy_defers_saving_the_latest_dialogue(self):
        with patch.object(record, 'schedule'):
            status, thread = self.call('POST', body={'projectId': None, 'workFolder': True})
            self.assertEqual(status, 200)
            directory = self.sv._resolve_sid(thread['id'])
            Session(path=directory).emit('user', text='during source copy', run_id='first')
            with FileLock(directory / record.PUBLICATION_LOCK, shared=True):
                with self.assertRaises(record.SourceChanged):
                    record._sync(directory)
                self.assertFalse(W.read(directory / record.STATE).get('errorCode'))
            record._sync(directory)
            _, view = self.call('GET', f"/{thread['id']}/record")
            self.assertEqual(view['status'], 'saved')
