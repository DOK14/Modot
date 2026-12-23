"""Real isolated preparation: deltas and lost journals."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from loop import safe_executor as S, directory_changes as J
from tools.test_executor_protected_reuse import ExecutorReuse


class LiveDelta(ExecutorReuse):
    def test_lost_watch_rebuilds_and_reads_current_source(self):
        first=self.check('from calc import add; assert add(3,1)==2')
        self.assertTrue(first.get('ok'),first)
        J._owner.submit(J.close).result()
        (self.code/'calc.py').write_text('def add(a,b):\n    return a+b\n')
        second=self.check('from calc import add; assert add(3,1)==4')
        self.assertTrue(second.get('ok'),second)
        self.assertFalse(second['process']['timingsMs']['sourceDirectReused'])

    def test_small_edit_does_not_scan_or_hash_unchanged_subtree(self):
        tree = self.code / 'untouched'
        tree.mkdir()
        for i in range(100):
            (tree / f'{i}.py').write_text('value = 1\n')
        first = self.check('from calc import add; assert add(3,1)==2')
        self.assertTrue(first.get('ok'), first)
        (self.code / 'calc.py').write_text('def add(a,b):\n    return a+b\n')
        original = S.os.scandir
        def scandir(path):
            if str(path).replace('\\', '/').endswith('/untouched'):
                raise AssertionError('unchanged subtree scanned')
            return original(path)
        acl = S._acl
        def grant(path, sid, access, **kwargs):
            if Path(path).name == 'workspace':
                raise AssertionError('whole workspace permissions reset')
            return acl(path, sid, access, **kwargs)
        # Exercise the actual AppContainer command, not a mocked copy result.
        with patch.object(S.os, 'scandir', side_effect=scandir), patch.object(S, '_acl', side_effect=grant):
            second = self.check('from calc import add; assert add(3,1)==4; print("delta-ok")')
        self.assertTrue(second.get('ok'), second)
        print('LIVE_DELTA', json.dumps(second['process']['timingsMs']))


class PathJournal(unittest.TestCase):
    def test_same_revision_different_source_kind_cannot_reuse_old_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'source'; root.mkdir(); (root/'current.txt').write_text('current')
            target=Path(temp)/'copy'; target.mkdir()
            lease=dict(reused=True)
            def prepare(populate):
                return S._prepare_source(root,target,lease,source_revision='same',readonly_source=True,
                    trusted_source=True,populate_workspace=populate,source_guard=None,
                    validate=lambda:None,verify_copy=lambda path:None,sid='fixture')
            with patch.object(S,'_acl'):
                prepare(lambda path:(path/'obsolete.txt').write_text('old manifest'))
                self.assertFalse(prepare(None))
            self.assertFalse((target/'obsolete.txt').exists())
            self.assertEqual((target/'current.txt').read_text(),'current')

    def test_case_only_rename_preserves_file_and_changed_link_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'source'; root.mkdir(); target=Path(temp)/'copy'
            (root/'Original.txt').write_text('preserve')
            cursor,_=J.changes(root); sizes=S._copy(root,target,previous={})
            (root/'Original.txt').rename(root/'original.txt')
            cursor,changed=J.changes(root,cursor)
            sizes=S._copy(root,target,previous=sizes,changed=changed)
            self.assertEqual((target/'original.txt').read_text(),'preserve')
            outside=Path(temp)/'outside.txt'; outside.write_text('private')
            try:
                (root/'link.txt').symlink_to(outside)
            except OSError:
                self.skipTest('Windows does not allow symbolic links for this account')
            _,changed=J.changes(root,cursor)
            with self.assertRaises(S.W.Problem):
                S._copy(root,target,previous=sizes,changed=changed)
            self.assertFalse((target/'link.txt').exists())

    def test_journal_overflow_never_certifies_empty_delta(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp); cursor,_=J.changes(root)
            # Exercise the real kernel buffer overflow (no polling during writes).
            for i in range(1400):
                (root/(str(i)+'x'*80)).touch()
            _,changed=J.changes(root,cursor)
            self.assertTrue(changed is None or len(changed)==1400)

    def test_edit_delete_rename_and_journal_loss_match_fresh_copy(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)/'source'; root.mkdir()
            target = Path(temp)/'copy'
            (root/'folder').mkdir(); (root/'folder/a.txt').write_text('one')
            (root/'b.txt').write_text('two')
            cursor, _ = J.changes(root)
            sizes = S._copy(root, target, previous={})
            (root/'folder').rename(root/'renamed')
            (root/'b.txt').unlink()
            (root/'renamed/a.txt').write_text('three')
            (root/'new.txt').write_text('new')
            cursor2, changes = J.changes(root, cursor)
            self.assertIsNotNone(changes)
            sizes = S._copy(root, target, previous=sizes, changed=changes)
            self.assertEqual({p.relative_to(target).as_posix():p.read_bytes() for p in target.rglob('*') if p.is_file()},
                             {p.relative_to(root).as_posix():p.read_bytes() for p in root.rglob('*') if p.is_file()})
            self.assertFalse((target/'folder').exists())
            self.assertEqual(sum(sizes.values()), 8)
            J._owner.submit(J.close).result()
            self.assertIsNone(J.changes(root, cursor2)[1], 'lost watch must not report no changes')

    def test_ignored_files_and_file_directory_transitions(self):
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)/'source'; root.mkdir(); target=Path(temp)/'copy'
            (root/'a').write_text('file')
            cursor,_=J.changes(root); sizes=S._copy(root,target,previous={})
            (root/'a').unlink(); (root/'a').mkdir(); (root/'a/b').write_text('child')
            (root/'.env').write_text('private')
            cursor,changes=J.changes(root,cursor)
            sizes=S._copy(root,target,previous=sizes,changed=changes)
            self.assertEqual((target/'a/b').read_text(),'child')
            self.assertFalse((target/'.env').exists())
            shutil.rmtree(root/'a'); (root/'a').write_text('file again')
            _,changes=J.changes(root,cursor)
            sizes=S._copy(root,target,previous=sizes,changed=changes)
            self.assertEqual((target/'a').read_text(),'file again')
            self.assertEqual(sizes,{'a':10})


if __name__ == '__main__':
    unittest.main()
