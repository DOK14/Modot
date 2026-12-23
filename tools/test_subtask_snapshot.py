import unittest
from loop import subtask_snapshot as S, workbench as W
from tools.test_conversations import ConversationFixture


class SnapshotTests(ConversationFixture, unittest.TestCase):
    def test_worktree_contains_dirty_unicode_files_without_environment_or_dependencies(
        self,
    ):
        source = self.root / "source"
        source.mkdir()
        w = dict(path=str(source))
        W.safe_git(w, ["init", "-b", "agent/source"])
        W.safe_git(w, ["config", "user.name", "Test"])
        W.safe_git(w, ["config", "user.email", "test@example.invalid"])
        (source / "说明.txt").write_text("old", encoding="utf8")
        (source / ".env").write_text("DO_NOT_COPY=secret", encoding="utf8")
        W.safe_git(w, ["add", "."])
        W.safe_git(w, ["commit", "-m", "base"])
        head = W.git_status(w)["head"]
        (source / "说明.txt").write_text("dirty current", encoding="utf8")
        (source / "new.txt").write_text("untracked", encoding="utf8")
        (source / "node_modules").mkdir()
        (source / "node_modules" / "private.txt").write_text(
            "dependency", encoding="utf8"
        )
        revision = W.current_revision(w)
        result = S.create(w, "a" * 32, revision)
        from pathlib import Path

        child = Path(result["path"])
        self.assertEqual(
            (child / "说明.txt").read_text(encoding="utf8"), "dirty current"
        )
        self.assertEqual((child / "new.txt").read_text(encoding="utf8"), "untracked")
        self.assertFalse((child / ".env").exists())
        self.assertFalse((child / "node_modules").exists())
        self.assertEqual(W.git_status(w)["head"], head)
        self.assertEqual(W.current_revision(w), revision)
        self.assertGreaterEqual(result["excludedCount"], 1)
        self.assertEqual((source / ".env").read_text(encoding="utf8"), "DO_NOT_COPY=secret")
        W.safe_git(w, ["worktree", "remove", "--force", str(child)])
