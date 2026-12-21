"""Exercise the packaged draft mount against the actual system FUSE driver."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from loop import check_material, project_transaction, project_work, workbench as W


def _fuse_available():
    if os.name != "posix":
        return False
    if sys.platform == "linux" and not os.path.exists("/dev/fuse"):
        return False
    try:
        import mfusepy  # noqa: F401
        return True
    except (ImportError, OSError, RuntimeError):
        return False


@unittest.skipUnless(os.name == "posix", "POSIX mount")
class DraftMount(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="Modot 草稿 #"))).resolve()
        self.enterContext(patch.dict(os.environ, HARNESS_DATA=str(root / "data")))
        self.project = root / "project"
        self.project.mkdir()
        self.source = self.project / "source.txt"
        self.source.write_text("original")
        (self.project / ".env").write_text("hidden")
        self.ws = W.register(str(self.project))
        self.view = project_transaction.View.create(
            root / "store", self.project, ["chat", "run", "project"],
            delivery=dict(conversationId="chat", taskId="task", resourceId="project"))
        self.view.replace("source.txt", b"staged")

    def command(self, script, **options):
        run = W.launch(self.ws, ["python", "-c", script], force_isolated=True,
                       project_view=self.view, **options)
        end = time.monotonic() + 15
        while time.monotonic() < end:
            page = W.process_output(run["id"])
            row = page["process"]
            if "cleanup" in row.get("timingsMs", {}):
                self.assertEqual(row["exitCode"], 0, page["text"])
                self.assertFalse(row.get("cleanupError"), row)
                self.assertFalse(Path(row["executionEnvironment"]["cwd"]).exists())
                self.assertFalse(self.view.record["mounts"])
                self.assertEqual(self.source.read_text(), "original")
                return row
            time.sleep(.05)
        W.stop_process(run["id"])
        self.fail(page)

    @unittest.skipUnless(_fuse_available(), "FUSE/macFUSE driver unavailable")
    def test_readonly_overlay_separates_material_outputs_and_original(self):
        run = self.command("""
import os
from pathlib import Path
assert Path('source.txt').read_text() == 'staged'
assert '.env' not in os.listdir('.')
try:
    Path('.env').read_bytes()
except (FileNotFoundError, PermissionError):
    pass
else:
    raise AssertionError('private file exposed')
try:
    Path('source.txt').write_text('denied')
except OSError:
    pass
else:
    raise AssertionError('read-only source was writable')
for op in (lambda: os.chmod('source.txt', 0o644), lambda: os.utime('source.txt', None)):
    try:
        op()
    except OSError:
        pass
    else:
        raise AssertionError('read-only source allowed metadata mutation')
Path('.harness-check/result.txt').write_text('retained')
(Path(os.environ['MODOT_TASK_OUTPUT']) / 'summary.txt').write_text('summary')
""", readonly_source=True, stage_material=lambda path: check_material.stage(path, None),
            retain_output=lambda path: (path / ".harness-check/result.txt").read_text())
        self.assertEqual(run["retainedOutput"], "retained")
        self.assertEqual((project_work.output_directory(self.view) / "summary.txt").read_text(), "summary")
        self.assertEqual(self.view.changes(), {"source.txt": "file"})
        self.assertEqual(self.view.read("source.txt", 0, 20), b"staged")
        self.view.discard()

    @unittest.skipUnless(_fuse_available(), "FUSE/macFUSE driver unavailable")
    def test_child_writes_publish_and_revert(self):
        self.command("""
import os, shutil, subprocess, sys
from pathlib import Path
assert Path('source.txt').read_text() == 'staged'
subprocess.run([sys.executable, '-c', "open('result.tmp','w').write('child')"], check=True)
Path('result.tmp').replace('result.txt')
shutil.copy2('result.txt', 'copied.txt')
os.chmod('copied.txt', 0o755)
os.utime('copied.txt', None)
assert Path('result.txt').read_text() == 'child'
assert Path('copied.txt').read_text() == 'child'
""")
        self.assertFalse((self.project / "result.txt").exists())
        self.assertFalse((self.project / "copied.txt").exists())
        self.assertEqual(self.view.read("result.txt", 0, 20), b"child")
        self.assertEqual(self.view.read("copied.txt", 0, 20), b"child")
        self.assertCountEqual(self.view.publish(lambda: None), ["source.txt", "result.txt", "copied.txt"])
        self.assertEqual(self.source.read_text(), "staged")
        self.assertEqual((self.project / "result.txt").read_text(), "child")
        self.assertEqual((self.project / "copied.txt").read_text(), "child")
        self.view.revert(lambda: None, lambda *_: False)
        self.assertEqual(self.source.read_text(), "original")
        self.assertFalse((self.project / "result.txt").exists())
        self.assertFalse((self.project / "copied.txt").exists())

    @unittest.skipUnless(_fuse_available(), "FUSE/macFUSE driver unavailable")
    def test_delete_directory_and_revert_its_contents(self):
        folder = self.project / "nested"
        folder.mkdir()
        (folder / "item").write_text("keep")
        self.command("from pathlib import Path; Path('nested/item').unlink(); Path('nested').rmdir()")
        self.assertEqual((folder / "item").read_text(), "keep")
        self.view.publish(lambda: None)
        self.assertFalse(folder.exists())
        self.view.revert(lambda: None, lambda *_: False)
        self.assertEqual((folder / "item").read_text(), "keep")

    def test_driver_unavailable_never_launches(self):
        with patch.dict("sys.modules", mfusepy=None), patch("loop.posix_sandbox._spawn") as spawn:
            with self.assertRaises(W.Problem) as denied:
                W.launch(self.ws, ["/bin/sh", "-c", "echo failure > leak"], project_view=self.view)
        spawn.assert_not_called()
        self.assertEqual(denied.exception.code, "project_fuse_missing")
        self.assertEqual(self.source.read_text(), "original")
        self.view.discard()


if __name__ == "__main__":
    unittest.main()
