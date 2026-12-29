"""Exercise confirmed archived-chat deletion through the authenticated API."""

from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from loop import subtasks, workbench as W
from loop.filelock import atomic_json
from loop.windows_paths import io_path
from tools.test_conversations import ConversationFixture


class ArchiveDeletionTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        runs = self.root / "runs"
        def start(text, cwd, blank, *, reserved_sid=None):
            name = reserved_sid or "session-" + str(len(list(runs.glob("session-*"))))
            directory = runs / name
            directory.mkdir(exist_ok=reserved_sid is not None)
            (directory / "cwd.txt").write_text(cwd, encoding="utf-8")
            return 200, {"session": name}

        def resolve(name):
            directory = runs / name
            return directory if directory.is_dir() else None

        self.sv._start = start
        self.sv._resolve_sid = resolve

    def create(self):
        code, item = self.call("POST")
        self.assertEqual(code, 200, item)
        return item["id"]

    def delete(self, ident, *, confirm=True):
        return self.call("POST", "/" + ident + "/delete", {"confirm": confirm})

    def archive(self, ident, archived=True):
        return self.call("POST", "/" + ident + "/archive", {"archived": archived})

    def test_only_confirmed_archived_conversation_is_removed(self):
        ident, other = self.create(), self.create()
        thread = W.registry()["threads"][ident]
        working = self.root / "my-project"
        working.mkdir()
        source = working / "README.md"
        source.write_text("working copy", encoding="utf-8")
        W.change_registry(lambda data: data["threads"][ident].update(
            workResource={"path": str(working), "permission": "read"}
        ))
        private = Path(W.workspace(thread["workspaceId"])["path"])
        imported = W.home() / "attachments" / ident / "sample"
        imported.mkdir(parents=True)
        (imported / "data.txt").write_text("attachment copy", encoding="utf-8")
        run = self.sv._resolve_sid(ident)
        self.assertEqual(self.delete(ident)[1].get("code"), "archive_required")
        self.assertEqual(self.archive(ident)[0], 200)
        self.assertEqual(self.delete(ident, confirm=1)[1].get("code"), "confirmation")
        self.assertEqual(self.delete(ident), (200, {"ok": True, "deleted": ident}))
        self.assertEqual(self.delete(ident)[0], 404)
        self.assertEqual([row["id"] for row in self.call("GET")[1]["threads"]], [other])
        self.assertNotIn(thread["workspaceId"], W.registry()["workspaces"])
        self.assertFalse(run.exists())
        self.assertFalse(private.exists())
        self.assertFalse(imported.exists())
        self.assertEqual(source.read_text(encoding="utf-8"), "working copy")

    def test_running_and_scheduled_conversations_are_protected(self):
        ident = self.create()
        self.assertEqual(self.archive(ident)[0], 200)
        with patch.object(W.RT, "status", return_value={"active": True}):
            self.assertEqual(self.delete(ident)[1].get("code"), "active_run")
        W.change_registry(lambda data: data["threads"][ident].update(scheduledPlanId="plan"))
        with patch("loop.scheduled_tasks.plan_exists", return_value=True):
            self.assertEqual(self.delete(ident)[1].get("code"), "schedule_history_managed")
        self.assertTrue(self.sv._resolve_sid(ident).exists())

    def test_reused_elevated_pid_with_access_denied_does_not_block_deletion(self):
        import ctypes
        from loop import runtime

        if runtime.os.name != "nt":
            return
        ident = self.create()
        self.assertEqual(self.archive(ident)[0], 200)
        run = self.sv._resolve_sid(ident)
        atomic_json(run / "runtime.json", dict(run_id="dead-run", pid=34644, identity="old-creation", state="running"))

        class FakeKernel:
            def __init__(self):
                self.OpenProcess = lambda *_args: 0
                self.CloseHandle = lambda *_args: 1
                self.GetProcessTimes = lambda *_args: 0

        with patch.object(ctypes, "WinDLL", return_value=FakeKernel()), patch.object(ctypes, "get_last_error", return_value=5):
            self.assertIsNone(runtime.identity(34644))
            st = runtime.status(run)
            self.assertFalse(st["active"])
            self.assertEqual(st["state"], "unknown")
            self.assertEqual(self.delete(ident), (200, {"ok": True, "deleted": ident}))

    def test_failed_cleanup_is_visible_and_retry_does_not_restore_partial_files(self):
        ident = self.create()
        self.assertEqual(self.archive(ident)[0], 200)
        run = self.sv._resolve_sid(ident)
        task_id = "a" * 32
        metadata = subtasks.directory(ident) / (task_id + ".json")
        atomic_json(metadata, dict(id=task_id, parentId=ident, state="completed"))
        remove = shutil.rmtree

        def deny_subtask_cleanup(path):
            if path == io_path(metadata.parent, tree=True):
                raise PermissionError("sharing violation")
            remove(path)

        with patch("shutil.rmtree", side_effect=deny_subtask_cleanup):
            self.assertEqual(self.delete(ident)[1].get("code"), "archive_cleanup_pending")
        self.assertFalse(run.exists())
        self.assertTrue(metadata.is_file())
        self.assertTrue(self.call("GET")[1]["threads"][0]["deletionPending"])
        self.assertEqual(self.archive(ident, False)[1].get("code"), "archive_cleanup_pending")
        self.assertEqual(self.delete(ident)[0], 200)
        self.assertFalse(metadata.parent.exists())
        self.assertEqual(self.call("GET")[1]["threads"], [])

    def test_registered_private_directory_must_be_owned(self):
        ident = self.create()
        self.assertEqual(self.archive(ident)[0], 200)
        workspace_id = W.registry()["threads"][ident]["workspaceId"]
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        W.change_registry(lambda data: data["workspaces"][workspace_id].update(path=str(unrelated)))
        self.assertEqual(self.delete(ident)[1].get("code"), "invalid_path")
        self.assertTrue(unrelated.is_dir())

    def test_private_tree_can_contain_long_paths(self):
        ident = self.create()
        workspace_id = W.registry()["threads"][ident]["workspaceId"]
        private = Path(W.workspace(workspace_id)["path"])
        fixture = private / ("nested-" + "a" * 90) / ("nested-" + "b" * 90) / ("nested-" + "c" * 90)
        io_path(fixture).mkdir(parents=True)
        io_path(fixture / "test.txt").write_text("archive fixture", encoding="utf-8")
        self.assertGreater(len(str(fixture)), 260)
        self.assertEqual(self.archive(ident)[0], 200)
        self.assertEqual(self.delete(ident)[0], 200)
        self.assertFalse(private.exists())

    def test_finished_subtask_children_are_removed_with_parent(self):
        parent, child, other = self.create(), self.create(), self.create()
        task_id, other_task_id = "a" * 32, "b" * 32
        W.change_registry(lambda data: data["threads"][child].update(
            subtaskOf={"parentId": parent, "taskId": task_id, "runId": "run-1"}
        ))
        child_ws = W.registry()["threads"][child]["workspaceId"]
        child_private = Path(W.workspace(child_ws)["path"])
        child_run = self.sv._resolve_sid(child)
        metadata = subtasks.directory(parent) / (task_id + ".json")
        other_metadata = subtasks.directory(other) / (other_task_id + ".json")
        row = dict(id=task_id, parentId=parent, parentRunId="run-1", childId=child,
                   state="running", goal="Finish the archived conversation's task")
        atomic_json(metadata, row)
        atomic_json(other_metadata, dict(id=other_task_id, parentId=other, state="running"))
        other_contents = other_metadata.read_bytes()

        self.assertEqual(self.archive(parent)[0], 200)
        self.assertEqual(self.delete(parent)[1].get("code"), "active_run")
        self.assertTrue(metadata.is_file())
        self.assertTrue(child_run.is_dir())

        atomic_json(metadata, dict(row, state="completed", result={"final": "fixture result"}))
        self.assertEqual(self.delete(parent), (200, {"ok": True, "deleted": parent}))
        self.assertFalse(metadata.parent.exists())
        self.assertEqual(other_metadata.read_bytes(), other_contents)
        self.assertIn(other, W.registry()["threads"])
        self.assertNotIn(child, W.registry()["threads"])
        self.assertNotIn(child_ws, W.registry()["workspaces"])
        self.assertFalse(child_run.exists())
        self.assertFalse(child_private.exists())
