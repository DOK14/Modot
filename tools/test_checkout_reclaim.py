"""Exercise checkout retirement with an isolated Modot profile and a real Git repository."""
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from loop import checkout_reclaim, project_task_view, project_transaction, workbench as W
from loop.filelock import FileLock
from tools.test_conversations import ConversationFixture


def git(root, *args):
    return W.safe_git({"path": str(root)}, list(args)).stdout.decode("utf8").strip()


def commit(root, title):
    git(root, "add", ".")
    git(root, "-c", "user.name=Modot Test", "-c", "user.email=test@example.invalid", "commit", "-m", title)
    return git(root, "rev-parse", "HEAD")


class CheckoutReclaimTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1",
                                     GIT_CONFIG_GLOBAL=str(self.root / "empty.gitconfig")))
        self.enterContext(patch.object(W.P, "data_root", return_value=self.root / "profile"))
        self.enterContext(patch("loop.code_service.RuntimeView._resolve_sid", side_effect=self.sv._resolve_sid))
        self.source = self.root / "source"
        self.source.mkdir()
        git(self.source, "init", "-b", "dev")
        (self.source / ".gitignore").write_text("ignored.txt\n")
        commit(self.source, "base")
        status, project = W.handle("POST", "/api/v2/projects", {},
                                   {"path": str(self.source), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        self.project, self.origin = project["id"], project["folderResourceId"]
        status, thread = self.call("POST", body={"title": "开发", "projectId": self.project})
        self.assertEqual(status, 200, thread)
        self.ident = thread["id"]

    def checkout(self, *, automatic=True):
        if automatic:
            status, chat = self.call("POST", "/" + self.ident + "/fork")
            self.assertEqual(status, 200, chat)
            self.ident = chat["id"]
        else:
            status, result = self.call("POST", "/" + self.ident + "/worktree-session",
                                       {"operation": "create", "resourceId": self.origin, "name": "测试"})
            self.assertEqual(status, 200, result)
        status, scope = self.call("GET", "/" + self.ident + "/scope")
        self.assertEqual(status, 200, scope)
        path = Path(scope["resources"][0]["path"])
        self.assertTrue(path.is_relative_to(self.root))
        self.assertNotEqual(path, self.source)
        return path, git(path, "branch", "--show-current")

    def test_only_delivered_work_is_retired_and_original_conversation_stays_usable(self):
        path, branch = self.checkout()
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])
        (path / "ready.txt").write_text("done")
        tip = commit(path, "finish task")
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])
        self.assertTrue(path.exists())
        git(self.source, "merge", "--ff-only", branch)
        self.assertEqual(len(checkout_reclaim.sweep(self.sv)), 1)
        self.assertFalse(path.exists())
        self.assertEqual(git(self.source, "rev-parse", branch), tip)
        self.assertEqual((self.source / "ready.txt").read_text(), "done")
        status, scope = self.call("GET", "/" + self.ident + "/scope")
        self.assertEqual(status, 200, scope)
        self.assertEqual(Path(scope["resources"][0]["path"]), self.source)
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])

    def delivered(self, **options):
        path, branch = self.checkout(**options)
        (path / ("task-" + path.name)).write_text("done")
        commit(path, "finish task")
        git(self.source, "merge", "--ff-only", branch)
        return path

    def test_merging_parent_does_not_retire_fresh_fork_of_its_work(self):
        parent, branch = self.checkout()
        (parent / "inherited.txt").write_text("parent")
        commit(parent, "parent task")
        child, _ = self.checkout()
        git(self.source, "merge", "--ff-only", branch)
        self.assertEqual(len(checkout_reclaim.sweep(self.sv)), 1)
        self.assertFalse(parent.exists())
        self.assertEqual((child / "inherited.txt").read_text(), "parent")
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])

    def test_confirming_checkout_handoff_wakes_reclamation(self):
        path, branch = self.checkout()
        (path / "ready.txt").write_text("task")
        tip = commit(path, "finish")
        suffix = "/" + self.ident + "/worktree-session"
        status, plan = W.handle("GET", "/api/v2/conversations/threads" + suffix,
                                {"resource": [self.origin]}, {}, self.sv)
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["blocked"], [])
        with patch.object(checkout_reclaim, "_wake", threading.Event()) as wake:
            status, result = self.call("POST", suffix, {"resourceId": self.origin, "confirm": True,
                                                        "token": plan["token"]})
            self.assertEqual(status, 200, result)
            self.assertTrue(wake.is_set())
        self.assertEqual(git(self.source, "rev-parse", "HEAD"), tip)
        self.assertEqual(len(checkout_reclaim.sweep(self.sv)), 1)
        self.assertFalse(path.exists())
        self.assertEqual(git(self.source, "rev-parse", branch), tip)

    def test_parked_tree_waits_for_personal_files_and_keeps_current_manual_checkout(self):
        parked = self.delivered()
        current = self.delivered(automatic=False)
        for name in ("ignored.txt", "notes.txt"):
            note = parked / name
            note.write_text("keep me")
            self.assertEqual(checkout_reclaim.sweep(self.sv), [])
            self.assertEqual(note.read_text(), "keep me")
            note.unlink()
        self.assertEqual(len(checkout_reclaim.sweep(self.sv)), 1)
        self.assertFalse(parked.exists())
        self.assertTrue(current.exists())
        status, scope = self.call("GET", "/" + self.ident + "/scope")
        self.assertEqual(status, 200, scope)
        self.assertEqual(Path(scope["resources"][0]["path"]), current)

    def test_launch_and_write_in_progress_are_skipped_then_checked_again(self):
        path = self.delivered()
        directory = self.sv._resolve_sid(self.ident)
        for lock in (directory / "launch.lock", W.writer_lock_path(path)):
            with FileLock(lock):
                self.assertEqual(checkout_reclaim.sweep(self.sv), [])
                self.assertTrue(path.exists())
        W.RT.register(directory, os.getpid())
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])
        self.assertTrue(path.exists())

    def test_tree_registered_as_another_project_is_retained(self):
        path = self.delivered()
        status, project = W.handle("POST", "/api/v2/projects", {},
                                   {"path": str(path), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        self.assertNotEqual(self.project, project["id"])
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])
        self.assertTrue(path.exists())

    def test_parked_sandbox_edits_remain_recoverable_until_discarded(self):
        path = self.delivered()
        draft = project_transaction.View.create(project_task_view.store(), path, [self.ident, "run", "resource"],
                                                delivery={"conversationId": self.ident, "taskId": "example"})
        draft.write("example.txt", 0, b"draft")
        draft.park()
        self.assertEqual(checkout_reclaim.sweep(self.sv), [])
        self.assertTrue(path.exists())
        draft.discard()
        self.assertEqual(len(checkout_reclaim.sweep(self.sv)), 1)
