"""Sealed baselines remain immutable and shared across independent worktrees."""

from pathlib import Path
import unittest
from unittest.mock import patch

from loop import change_history as H, subtask_snapshot as S, workbench as W
from tools.test_conversations import ConversationFixture


class SubtaskSnapshotReuseTests(ConversationFixture, unittest.TestCase):
    def make_workspace(self, files):
        source = self.root / "parent-code"
        source.mkdir()
        for name, text in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf8")
        workspace = W.register(str(source))
        W.safe_git(workspace, ["init", "-b", "benchmark"])
        W.safe_git(workspace, ["add", "."])
        W.safe_git(workspace, ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                               "commit", "-m", "source"])
        return source, workspace

    def test_larger_tree_is_filtered_once_and_keeps_distinct_worktrees(self):
        files = {f"src/{number:04}.txt": "source\n" for number in range(2002)}
        files[".env"] = "fixture data\n"
        source, workspace = self.make_workspace(files)
        revision = W.current_revision(workspace)
        first = S.create(workspace, "a" * 32, revision, scope=["same-parent", "same-run"])
        self.assertEqual(first["fileCount"], 2002)
        self.assertFalse(first["reusedBaseline"])
        self.assertNotIn("manifest", first)
        self.assertFalse((Path(first["path"]) / ".env").exists())
        (source / "src/0000.txt").write_text("live change\n", encoding="utf8")
        with patch.object(S, "_filtered", side_effect=AssertionError("cache hit must not rescan")):
            second = S.create(workspace, "b" * 32, revision, scope=["same-parent", "same-run"])
        self.assertTrue(second["reusedBaseline"])
        self.assertEqual(first["baseline"], second["baseline"])
        self.assertNotEqual(first["path"], second["path"])
        (Path(first["path"]) / "src/0000.txt").write_text("first child\n", encoding="utf8")
        self.assertEqual((Path(second["path"]) / "src/0000.txt").read_text(encoding="utf8"), "source\n")
        self.assertEqual((source / "src/0000.txt").read_text(encoding="utf8"), "live change\n")
        with self.assertRaises(W.Problem) as raised:
            S.create(workspace, "c" * 32, revision, scope=["other-parent", "same-run"])
        self.assertEqual(raised.exception.code, "revision_conflict")

    def test_first_child_can_import_the_exact_historical_candidate(self):
        source, workspace = self.make_workspace({"module.py": "answer = 1\n"})
        path = source / "module.py"
        path.write_text("answer = 2\n", encoding="utf8")
        revision = W.current_revision(workspace)
        with H.database() as db:
            snapshot_id, manifest = H.snapshot(db, workspace)
        path.write_text("answer = 3\n", encoding="utf8")
        child = S.create(workspace, "d" * 32, revision, scope=["parent", "run"],
                         sealed=lambda: (snapshot_id, manifest))
        self.assertEqual(child["sourceSnapshot"], snapshot_id)
        self.assertEqual((Path(child["path"]) / "module.py").read_text(encoding="utf8"), "answer = 2\n")
        self.assertEqual(path.read_text(encoding="utf8"), "answer = 3\n")
