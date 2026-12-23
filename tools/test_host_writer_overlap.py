"""同一检出中的宿主命令和直接保存通过真实会话身份争用文件。"""
import os
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from loop import agent_gateway, code_service as C, managed_checkouts, permissions, project_processes
from loop import projects, workbench as W
from loop.tools import reset_call, set_call
from tools.test_conversations import ConversationFixture


@unittest.skipUnless(os.name == "nt", "Windows host process")
class HostWriterOverlapTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.enterContext(patch.dict(os.environ, HARNESS_DATA=str(self.root)))
        self.enterContext(patch.object(managed_checkouts, "checkout_root", return_value=self.root / "trees"))

    def project(self, folder, git=False):
        folder.mkdir()
        (folder / "note.txt").write_bytes(b"base")
        if git:
            ws = dict(path=str(folder))
            W.safe_git(ws, ["init", "-b", "dev"])
            W.safe_git(ws, ["add", "note.txt"])
            W.safe_git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                            "commit", "-m", "initial"])
        status, project = W.handle("POST", "/api/v2/projects", {},
                                   dict(path=str(folder), confirm=True), self.sv)
        self.assertEqual(status, 200, project)
        return project

    def chat(self, project):
        status, thread = self.call("POST", body=dict(
            projectId=project["id"], permissionMode="full", confirmFullAccess=True,
            sandboxDraft=False, worktreeMode="local"))
        self.assertEqual(status, 200, thread)
        sid = thread["id"]
        runtime = W.RT.register(self.root / sid, os.getpid())
        projects.snapshot(sid)
        permissions.freeze(runtime["run_id"], sid)
        source = dict(sessionId=sid, runId=runtime["run_id"], role="executor",
                      nativeExecutor=True, logicalTaskId=uuid4().hex)
        return SimpleNamespace(root=W.workspace(projects.conversation(sid)["workspaceId"])["path"],
                               rid=project["folderResourceId"], source=source)

    @contextmanager
    def action(self, chat, tool):
        source = dict(chat.source, tool=tool, actionId=uuid4().hex)
        token = set_call(source)
        try:
            yield source
        finally:
            reset_call(token)

    def write(self, chat, path, text, **options):
        with self.action(chat, "write_project_file"):
            return C.invoke(chat.root, "write", chat.rid, relative_path=path, text=text, **options)

    def shell(self, chat, script, *, background=False):
        with self.action(chat, "run_project_shell") as source:
            payload = dict(operation="shell-start", context=source, args=dict(
                resource_id=chat.rid, argv=[sys.executable, "-I", "-B", "-c", script],
                outside_reason=None, timeout=30, yield_time_ms=0 if background else 5000))
            try:
                return agent_gateway.dispatch(source["sessionId"], payload, server=self.sv)
            except W.Problem as error:
                return dict(ok=False, code=error.code, error=error.message)

    @contextmanager
    def running(self, chat):
        # 真实子进程报告首次写入，再等测试放行。机器快慢不决定争用顺序。
        ready, release = self.root / uuid4().hex, self.root / uuid4().hex
        script = (
            "from pathlib import Path\nimport time\n"
            "Path('note.txt').write_text('running')\n"
            f"Path({str(ready)!r}).touch()\n"
            f"while not Path({str(release)!r}).exists(): time.sleep(.02)\n"
            "Path('note.txt').write_text('finished')"
        )
        result = self.shell(chat, script, background=True)
        self.assertTrue(result.get("background"), result)
        job = next(job for job in project_processes.owned_jobs() if job.id == result["operationId"])
        try:
            while not ready.exists():
                self.assertFalse(job.done.wait(.02), job.result)
            yield job
        finally:
            release.touch()
            self.assertTrue(job.done.wait(15))
            self.assertTrue(job.result["ok"], job.result)

    def test_same_checkout_blocks_second_command_but_independent_checkout_can_run(self):
        folder = self.root / "repo"
        project = self.project(folder, git=True)
        a, b = self.chat(project), self.chat(project)
        overwrite = "from pathlib import Path; Path('note.txt').write_text('peer')"
        with self.running(a) as job:
            denied = self.shell(b, overwrite)
            self.assertEqual(denied.get("code"), "writer_busy", denied)
            self.assertFalse(denied.get("processId"))
            self.assertEqual((folder / "note.txt").read_text(), "running")
            with self.action(b, "manage_worktrees"):
                b.rid = managed_checkouts.manage(b.root, "create", name="independent")["current"]
            other = Path(projects.scope(b.source["sessionId"])["resources"][0]["path"])
            self.assertNotEqual(other, folder)
            saved = self.shell(b, overwrite)
            self.assertTrue(saved["ok"], saved)
            self.assertEqual((other / "note.txt").read_text(), "peer")
            self.assertFalse(job.done.is_set())
        self.assertEqual((folder / "note.txt").read_text(), "finished")
        self.assertEqual((other / "note.txt").read_text(), "peer")

    def test_isolated_check_can_read_during_a_live_host_command(self):
        folder = self.root / "repo"
        project = self.project(folder, git=True)
        a, b = self.chat(project), self.chat(project)
        with self.running(a) as job, self.action(b, "run_project_check") as source:
            payload = dict(operation="check-start", context=source, args=dict(
                resource_id=b.rid, purpose="exploration", yield_time_ms=20000,
                script="from pathlib import Path; print(Path('note.txt').read_text())"))
            result = agent_gateway.dispatch(source["sessionId"], payload, server=self.sv)
            self.assertEqual(result.get("verification", {}).get("status"), "passed", result)
            process = W.process_record(result["execution"]["processId"])
            self.assertEqual(C.output_page(source["sessionId"], process["id"])["text"].strip(), "running")
            self.assertIn(process["isolation"], {"appcontainer-task-copy", "appcontainer-project-overlay"})
            self.assertFalse(job.done.is_set())
        self.assertEqual((folder / "note.txt").read_text(), "finished")

    def nested_chats(self, git):
        parent = self.root / ("git" if git else "plain")
        outer = self.chat(self.project(parent, git))
        inner = self.chat(self.project(parent / "child", git))
        return parent, outer, inner

    def edit_in_workroom(self, folder, path, *, busy):
        workspace = W.register(str(folder))
        route = f"/api/v2/workspaces/{workspace['id']}/file"
        status, original = W.handle("GET", route, {"path": [path]}, {}, self.sv)
        self.assertEqual(status, 200, original)
        edit = dict(path=path, text="manual", expectedRevision=original["revision"])
        status, result = W.handle("POST", route, {}, edit, self.sv)
        if busy:
            self.assertEqual((status, result.get("code")), (409, "writer_busy"), result)
            self.assertEqual((folder / path).read_text(), original["text"])
        else:
            self.assertEqual(status, 200, result)
            self.assertEqual((folder / path).read_text(), "manual")

    def test_child_command_blocks_only_files_under_child(self):
        for git in (False, True):
            with self.subTest(git=git):
                parent, outer, inner = self.nested_chats(git)
                path = "child/new.txt"
                with self.running(inner) as job:
                    outside = self.write(outer, "outside.txt", "outside", create=True)
                    self.assertTrue(outside["ok"], outside)
                    self.assertEqual((parent / "outside.txt").read_text(), "outside")
                    self.edit_in_workroom(parent, "outside.txt", busy=False)
                    self.edit_in_workroom(parent, "child/note.txt", busy=True)
                    inside = self.write(outer, path, "inside", create=True)
                    self.assertEqual(inside.get("code"), "writer_busy", inside)
                    self.assertFalse((parent / path).exists())
                    self.assertFalse(job.done.is_set())
                saved = self.write(outer, path, "after", create=True)
                self.assertTrue(saved["ok"], saved)
                self.assertEqual((parent / path).read_text(), "after")

    def test_parent_command_blocks_child_write_until_exit(self):
        for git in (False, True):
            with self.subTest(git=git):
                parent, outer, inner = self.nested_chats(git)
                path = parent / "child" / "new.txt"
                with self.running(outer) as job:
                    self.edit_in_workroom(parent / "child", "note.txt", busy=True)
                    saved = self.write(inner, "new.txt", "inside", create=True)
                    self.assertEqual(saved.get("code"), "writer_busy", saved)
                    self.assertFalse(path.exists())
                    self.assertFalse(job.done.is_set())
                saved = self.write(inner, "new.txt", "after", create=True)
                self.assertTrue(saved["ok"], saved)
                self.assertEqual(path.read_text(), "after")

    def test_command_cannot_enter_during_a_file_save(self):
        for git in (False, True):
            with self.subTest(git=git):
                parent, outer, inner = self.nested_chats(git)
                entered, resume = threading.Event(), threading.Event()
                save = C._save_direct_file_edit

                def paused(*args, **kwargs):
                    entered.set()
                    self.assertTrue(resume.wait(15))
                    return save(*args, **kwargs)

                with patch.object(C, "_save_direct_file_edit", paused), ThreadPoolExecutor(1) as pool:
                    pending = pool.submit(self.write, outer, "child/new.txt", "first", create=True)
                    try:
                        self.assertTrue(entered.wait(8))
                        second = self.shell(inner, "from pathlib import Path; Path('new.txt').write_text('peer')")
                        self.assertEqual(second.get("code"), "writer_busy", second)
                        self.assertFalse((parent / "child" / "new.txt").exists())
                    finally:
                        resume.set()
                    first = pending.result()
                self.assertTrue(first["ok"], first)
                self.assertEqual((parent / "child" / "new.txt").read_text(), "first")

    def test_file_edits_keep_version_checks_between_sessions(self):
        folder = self.root / "repo"
        project = self.project(folder, git=True)
        a, b = self.chat(project), self.chat(project)
        path = folder / "note.txt"
        original = W.digest(path.read_bytes())
        first = self.write(a, "note.txt", "first", expected_revision=original)
        self.assertTrue(first["ok"], first)
        other = self.write(b, "other.txt", "independent", create=True)
        self.assertTrue(other["ok"], other)
        stale = self.write(b, "note.txt", "stale", expected_revision=original)
        self.assertEqual(stale.get("code"), "revision_conflict", stale)
        self.assertEqual(path.read_text(), "first")
        current = self.write(b, "note.txt", "second", expected_revision=W.digest(path.read_bytes()))
        self.assertTrue(current["ok"], current)
        self.assertEqual(path.read_text(), "second")
        self.assertEqual((folder / "other.txt").read_text(), "independent")
