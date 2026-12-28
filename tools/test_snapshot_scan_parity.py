"""Check ordinary workspace scans against independent reads, without tool hints."""
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop.engines.workspace_diff import diff_workspace_snapshots, snapshot_workspace_files


def _inventory(root):
    result = {}
    for folder, _, names in os.walk(root):
        for name in names:
            path = Path(folder) / name
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def _backdated_write(path, data):
    path.write_bytes(data)
    os.utime(path, (1600000000, 1600000000))


class SnapshotParityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "plain"
        self.root.mkdir()

    def assert_scan(self, reference=None):
        expected = _inventory(self.root)
        snap = snapshot_workspace_files(self.root, reference=reference)
        self.assertFalse(snap["incomplete"])
        self.assertEqual(set(snap["files"]), set(expected))
        for rel, body in expected.items():
            item = snap["files"][rel]
            self.assertEqual(item["hash"], hashlib.sha256(body).hexdigest(), rel)
            self.assertEqual(item["size"], len(body), rel)
            if isinstance(item["bytes"], bytes):
                self.assertEqual(item["bytes"], body, rel)
        return expected, snap

    def test_unannounced_edits_in_4001_files(self):
        nested = self.root / "另一个目录"
        nested.mkdir()
        for i in range(4001):
            folder = nested if i >= 3999 else self.root
            _backdated_write(folder / f"{i:04}.txt", b"original\n")
        old, before = self.assert_scan()
        _backdated_write(self.root / "0000.txt", b"rewritten")
        (self.root / "0001.txt").unlink()
        (self.root / "added.txt").write_bytes(b"new\n")
        _backdated_write(nested / "3999.txt", b"rewritten")
        temp = self.root.parent / "replace.tmp"
        _backdated_write(temp, b"replaced\n")
        os.replace(temp, nested / "4000.txt")
        new, after = self.assert_scan(before)
        diff = diff_workspace_snapshots(before, after, self.root)
        self.assertFalse(diff["incomplete"])
        expected = {
            path: (old.get(path), new.get(path))
            for path in old.keys() | new.keys() if old.get(path) != new.get(path)
        }
        self.assertEqual(diff["filesChanged"], len(expected))
        self.assertEqual({c["path"]: (c["beforeBytes"], c["afterBytes"]) for c in diff["changes"]}, expected)
        self.assertEqual(diff["importedCount"], 0)

    def test_binary_boundaries_and_truncation(self):
        for i in range(130):
            (self.root / f"pad-{i}").write_bytes(b"ok")
        sizes = (1, 4095, 4096, 4097, 65535, 65536, 65537, 4194303, 4194304, 4194305)
        for size in sizes:
            _backdated_write(self.root / str(size), bytes(size))
        _, before = self.assert_scan()
        for size in sizes:
            _backdated_write(self.root / str(size), bytes(size - 1) + b"\xff")
        _, after = self.assert_scan(before)
        diff = diff_workspace_snapshots(before, after, self.root)
        self.assertFalse(diff["incomplete"])
        self.assertEqual({c["path"] for c in diff["changes"]}, {str(n) for n in sizes})
        _backdated_write(self.root / "4097", b"")
        _, empty = self.assert_scan(after)
        diff = diff_workspace_snapshots(after, empty, self.root)
        self.assertEqual([(c["path"], c["status"], c["afterBytes"]) for c in diff["changes"]],
                         [("4097", "modified", b"")])

    def test_unreadable_file_with_unchanged_metadata(self):
        # Use the parallel reader as well as the single-file error path.
        for i in range(160):
            (self.root / f"extra-{i}").write_bytes(b"ok")
        target = self.root / "denied"
        _backdated_write(target, b"before")
        _, before = self.assert_scan()
        _backdated_write(target, b"edited")
        if os.name == "nt":
            import _winapi
            handle = _winapi.CreateFile(str(target), _winapi.GENERIC_READ, 0, 0,
                                        _winapi.OPEN_EXISTING, 0, 0)
            try:
                denied = snapshot_workspace_files(self.root, reference=before)
            finally:
                _winapi.CloseHandle(handle)
        else:
            mode = target.stat().st_mode
            target.chmod(0)
            try:
                if os.access(target, os.R_OK):
                    self.skipTest("process can still read mode 000")
                denied = snapshot_workspace_files(self.root, reference=before)
            finally:
                target.chmod(mode)
        diff = diff_workspace_snapshots(before, denied, self.root)
        self.assertTrue(diff["incomplete"])
        self.assertIn("denied", diff["unverifiedPaths"])
        self.assertFalse(diff["changes"])
        _, after = self.assert_scan(before)
        self.assertEqual(diff_workspace_snapshots(before, after, self.root)["filesChanged"], 1)

    def test_short_read_and_overflow_preserve_exact_versions(self):
        # 144 files cover multiple read windows and spill beyond 8 MiB.
        for i in range(144):
            _backdated_write(self.root / f"{i:03}.bin", bytes(65536))
        original, before = self.assert_scan()
        target = self.root / "143.bin"
        _backdated_write(target, b"new!" + bytes(65532))
        real_read = os.read
        def short_read(fd, amount):
            return real_read(fd, 1024 if amount == 65537 else amount)
        with patch.object(os, "read", short_read):
            edited, after = self.assert_scan(before)
        target.write_bytes(b"subsequent edit")
        diff = diff_workspace_snapshots(before, after, self.root)
        self.assertFalse(diff["incomplete"])
        self.assertEqual([(c["path"], c["beforeBytes"], c["afterBytes"]) for c in diff["changes"]],
                         [(target.name, original[target.name], edited[target.name])])

    @unittest.skipIf(os.name == "nt", "requires permission to create a symlink")
    def test_link_swapped_in_after_enumeration_is_classified_as_a_link(self):
        from loop.engines import workspace_diff as wd
        original = wd._inspect_file_content
        path = self.root / "file"
        path.write_bytes(b"regular")
        outside = self.root.parent / "outside"
        outside.write_bytes(b"outside contents")

        def swap_then_inspect(current, **kwargs):
            path.unlink()
            path.symlink_to(outside)
            return original(current, **kwargs)

        with patch.object(wd, "_inspect_file_content", side_effect=swap_then_inspect):
            snap = snapshot_workspace_files(self.root)
        self.assertEqual(snap["files"]["file"]["bytes"]["linkTarget"], str(outside))
        self.assertEqual(snap["files"]["file"]["kind"], "symlink")
        self.assertEqual(snap["scanStats"]["bytesRead"], 0)

    @unittest.skipIf(os.name == "nt", "requires permission to create a symlink")
    def test_symlink_is_recorded_without_following_it(self):
        for i in range(130):
            (self.root / str(i)).write_bytes(b"ordinary file")
        outside = self.root.parent / "outside"
        outside.write_bytes(b"outside contents")
        (self.root / "link").symlink_to(outside)
        entry = snapshot_workspace_files(self.root)["files"]["link"]
        self.assertEqual(entry["kind"], "symlink")
        self.assertEqual(entry["bytes"]["linkTarget"], str(outside))
