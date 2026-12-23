"""Background shell completion and recovery keep the original operation."""

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from loop import check_sessions, code_service, managed_checkouts, project_processes, project_task_view
from loop import permissions, projects, project_transaction, workbench
from loop.executor_core import ExecutorCore
from loop.tools import reset_call, set_call
from tools.test_conversations import ConversationFixture


@unittest.skipUnless(os.name == "nt", "Windows host process")
class HostCommandReceiptTests(ConversationFixture, unittest.TestCase):
    @patch.dict(os.environ)
    def test_background_command_stays_on_its_checkout_while_the_chat_moves(self):
        os.environ["HARNESS_DATA"] = str(self.root)
        folder = self.root / "project"
        folder.mkdir()
        ws = dict(path=str(folder))
        workbench.git(ws, ["init", "-b", "dev"])
        workbench.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "commit", "--allow-empty", "-m", "initial"])
        status, project = workbench.handle(
            "POST", "/api/v2/projects", {}, {"path": str(folder), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        status, thread = self.call("POST", body=dict(projectId=project["id"], permissionMode="full",
                                                    confirmFullAccess=True, sandboxDraft=False))
        self.assertEqual(status, 200, thread)
        ident = thread["id"]
        directory = self.root / ident
        runtime = workbench.RT.register(directory, os.getpid())
        projects.snapshot(ident)
        permissions.freeze(runtime["run_id"], ident)
        root = workbench.workspace(projects.conversation(ident)["workspaceId"])["path"]
        source = dict(sessionId=ident, runId=runtime["run_id"], nativeExecutor=True, role="executor",
                      logicalTaskId=uuid4().hex, tool="run_project_shell")
        self.addCleanup(reset_call, set_call(source))
        with patch.object(managed_checkouts, "checkout_root", return_value=self.root / "trees"):
            first = managed_checkouts.manage(root, "create", name="A1")["current"]
            second = managed_checkouts.manage(root, "create", name="A2")["current"]
        script = (
            "import time\nfrom pathlib import Path\n"
            "with Path('started').open('a') as f: f.write('1')\n"
            "while not Path('finish').exists(): time.sleep(0.02)\n"
            "print('finished', Path.cwd().name, flush=True)\n"
        )
        for action in ("finish", "stop", "revoke"):
            with self.subTest(action=action):
                managed_checkouts.manage(root, "select", checkout_id=first)
                path = Path(projects.scope(ident)["resources"][0]["path"])
                (path / "finish").unlink(missing_ok=True)
                (path / "started").unlink(missing_ok=True)
                receipt = project_processes.start(root, dict(source, actionId=uuid4().hex), dict(
                    argv=[sys.executable, "-c", script], timeout=15, outside_reason=None, yield_time_ms=0,
                    resource_id=first), directory, lambda: None)
                job = next(j for j in project_processes.owned_jobs() if j.id == receipt["operationId"])
                query = dict(operation_id=job.id, resource_id=first)
                try:
                    while not (path / "started").exists() or not job.process_id:
                        self.assertFalse(job.done.wait(.02), job.result)
                    managed_checkouts.manage(root, "select", checkout_id=second)
                    other = Path(projects.scope(ident)["resources"][0]["path"])
                    current = project_processes.query(root, source, query, directory, lambda: None)
                    self.assertEqual(current["execution"]["state"], "running", current)
                    self.assertEqual(current["processId"], job.process_id)
                    with self.assertRaises(workbench.Problem):
                        code_service.context_resource(root, first, "execute")
                    if action == "finish":
                        (path / "finish").touch()
                    elif action == "stop":
                        project_processes.query(root, source, dict(query, action="stop"), directory, lambda: None)
                    else:
                        permissions.change_preset(dict(mode="auto", expectedRevision=permissions.profile(ident)["revision"]), ident)
                    self.assertTrue(job.done.wait(10))
                    result = project_processes.query(root, source, query, directory, lambda: None)
                    self.assertEqual(result["processId"], current["processId"])
                    self.assertFalse((other / "started").exists())
                    self.assertEqual((path / "started").read_text(), "1")
                    if action == "finish":
                        self.assertTrue(result["ok"], result)
                        self.assertIn("finished " + path.name, result["output"])
                    else:
                        self.assertEqual(result["code"], "cancelled" if action == "stop" else "approval_revoked")
                finally:
                    if not job.done.is_set():
                        job.cancel.set()
                        job.done.wait(12)

    def test_owner_can_resume_during_host_command_but_writers_stay_exclusive(self):
        self.check_host_command_overlap(git_project=False)

    def test_peer_can_move_to_worktree_during_host_command(self):
        self.check_host_command_overlap(git_project=True)

    @patch.dict(os.environ)
    def check_host_command_overlap(self, *, git_project):
        os.environ["HARNESS_DATA"] = str(self.root)
        folder = self.root / "project"
        folder.mkdir()
        if git_project:
            ws = dict(path=str(folder))
            workbench.git(ws, ["init", "-b", "dev"])
            workbench.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "commit", "--allow-empty", "-m", "initial"])
        status, project = workbench.handle(
            "POST", "/api/v2/projects", {}, {"path": str(folder), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        rid = project["folderResourceId"]
        options = dict(projectId=project["id"], permissionMode="full", confirmFullAccess=True,
                       sandboxDraft=False, worktreeMode="local")
        status, thread = self.call("POST", body=options)
        self.assertEqual(status, 200, thread)
        ident = thread["id"]
        status, other = self.call("POST", body=options)
        self.assertEqual(status, 200, other)
        directory = self.root / ident
        # 模拟发起命令的上一轮已退出，只有宿主托管的后台命令仍在运行。
        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as previous:
            runtime = workbench.RT.register(directory, previous.pid)
            previous.communicate(timeout=5)
        projects.snapshot(ident)
        permissions.freeze(runtime["run_id"], ident)
        root = workbench.workspace(projects.conversation(ident)["workspaceId"])["path"]
        source = dict(sessionId=ident, runId=runtime["run_id"], actionId=uuid4().hex, tool="run_project_shell",
                      nativeExecutor=True, role="executor", logicalTaskId=uuid4().hex)
        script = (
            "from pathlib import Path\nimport time\nPath('ready').touch()\n"
            "while not Path('finish').exists(): time.sleep(0.02)\n"
        )
        token = set_call(source)
        self.addCleanup(reset_call, token)
        receipt = project_processes.start(root, source, dict(
            argv=[sys.executable, "-c", script], cwd=str(folder), timeout=10, outside_reason=None,
            yield_time_ms=0, await_result=True, resource_id=rid, draft_id=None,
        ), directory, lambda: None)
        self.assertTrue(receipt.get("background"), receipt)
        job = next(job for job in project_processes.owned_jobs() if job.id == receipt["operationId"])
        try:
            while not (folder / "ready").exists():
                self.assertFalse(job.done.wait(.02), job.result)
            self.assertEqual(workbench.guard_continuation(directory, "workspace", self.sv), "workspace")
            self.assertEqual(workbench.guard_continuation(self.root / other["id"], "workspace", self.sv), "workspace")
            projects.snapshot(other["id"])
            other_root = workbench.workspace(projects.conversation(other["id"])["workspaceId"])["path"]
            peer = set_call(dict(source, sessionId=other["id"], runId=uuid4().hex, actionId=uuid4().hex,
                                 tool="write_project_file"))
            try:
                blocked = code_service.invoke(other_root, "write", rid, relative_path="peer.txt", create=True, text="peer")
                self.assertEqual(blocked.get("code"), "writer_busy", blocked)
                self.assertFalse((folder / "peer.txt").exists())
                if git_project:
                    self.assertIn("manage_worktrees", blocked["error"])
                    with patch.object(managed_checkouts, "checkout_root", return_value=self.root / "trees"):
                        moved = managed_checkouts.manage(other_root, "create", name="独立开发")
                    saved = code_service.invoke(other_root, "write", moved["current"],
                                                relative_path="peer.txt", create=True, text="peer")
                    self.assertTrue(saved["ok"], saved)
                    self.assertFalse(job.done.is_set())
                    self.assertFalse((folder / "peer.txt").exists())
                    self.assertEqual(projects.tool_read(other_root, moved["current"], "peer.txt")["text"], "peer")
                else:
                    self.assertNotIn("manage_worktrees", blocked["error"])
            finally:
                reset_call(peer)
            write = set_call(dict(source, actionId=uuid4().hex, tool="write_project_file"))
            try:
                blocked = code_service.invoke(root, "write", rid, relative_path="new.txt", create=True, text="new")
            finally:
                reset_call(write)
            self.assertEqual(blocked.get("code"), "writer_busy", blocked)
            self.assertFalse((folder / "new.txt").exists())
        finally:
            (folder / "finish").touch()
            self.assertTrue(job.done.wait(12))
        self.assertTrue(job.result["ok"], job.result)
        self.assertEqual(workbench.guard_continuation(self.root / other["id"], "workspace", self.sv), "workspace")

    def test_host_command_yields_and_keeps_its_result_without_a_draft(self):
        environment = patch.dict(os.environ, HARNESS_DATA=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)
        status, thread = self.call("POST", body={"permissionMode": "full", "confirmFullAccess": True,
                                                 "sandboxDraft": False})
        self.assertEqual(status, 200, thread)
        ident = thread["id"]
        directory = self.root / "runs" / ident
        directory.mkdir(parents=True, exist_ok=True)
        runtime = workbench.RT.register(directory, os.getpid())
        task_id = uuid4().hex
        source = dict(sessionId=ident, runId=runtime["run_id"], actionId=uuid4().hex,
                      nativeExecutor=True, role="executor", logicalTaskId=task_id)
        executor = SimpleNamespace(session=SimpleNamespace(dir=directory, run_id=source["runId"]),
                                   task={"id": task_id})
        messages = []
        operation = check_sessions.operation_identity(source)
        outside = self.root / "external-cwd"
        outside.mkdir()
        gate = outside / "finish.txt"
        script = (
            "import time\nfrom pathlib import Path\n"
            "while not Path('finish.txt').exists():\n    time.sleep(0.02)\n"
            "print('background host marker', flush=True)\n"
        )
        token = set_call(source)
        job = None
        try:
            receipt = project_processes.start(self.root, source, dict(
                argv=[sys.executable, "-c", script], cwd=str(outside), timeout=10, outside_reason=None,
                yield_time_ms=0, await_result=True, resource_id=None, draft_id=None,
            ), directory, lambda: None)
            with project_processes._lock:
                job = project_processes._jobs.get((str(workbench.home()), operation))
            self.assertTrue(receipt.get("background"), receipt)
            self.assertEqual(receipt["operationId"], operation)
            self.assertEqual(receipt["readOutput"], {"tool": "project_process", "operation_id": operation})
            self.assertIsNotNone(job)
            self.assertEqual(ExecutorCore.awaited_background(executor, messages), ([operation], False))
            gate.touch()
            self.assertTrue(job.done.wait(12))
            result = project_processes.query(self.root, source, {"operation_id": operation, "after": 0},
                                             directory, lambda: None)
            self.assertEqual(result["execution"], {"state": "completed", "exitCode": 0}, result)
            self.assertEqual(result["isolation"], "host-full-access")
            self.assertIn("background host marker", result["output"])
            saved = code_service.operation(ident, operation)
            self.assertTrue(saved["backgroundPublished"])
            self.assertIsNone(saved["draftId"])
            self.assertEqual(ExecutorCore.awaited_background(executor, messages), ([], True))
            self.assertIn("background host marker", messages[-1].content)
        finally:
            if job is not None and not job.done.is_set():
                job.cancel.set()
                job.done.wait(12)
            reset_call(token)


@unittest.skipUnless(os.name == "nt", "Windows checkout and process identities")
class ProjectProcessReceiptTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.session = "shell-receipt-test"
        self.directory = self.root / "runs" / self.session
        self.directory.mkdir(parents=True)
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = dict(sessionId=self.session, runId="fixture-run", actionId="a" * 32)
        self.resource = "fixture-resource"
        self.operation = check_sessions.operation_identity(self.source)
        self.owner = dict(pid=os.getpid(), identity=workbench.RT.identity(os.getpid()))
        self.store = project_task_view.store()
        self.view = project_transaction.View.create(self.store, self.project,
            [self.session, self.source["runId"], self.resource])
        self.view.replace("result.txt", b"staged")
        self.view.record["backgroundShells"] = {self.operation: self.owner, "other-job": self.owner}
        self.view.save()
        code_service.record(self.session, dict(id=self.operation, operation="shell",
            source=self.source, owner=self.owner, state="running", backgroundYielded=True,
            draftId=self.view.marker.stem))
        self.job = project_processes.Command(self.root, self.source, self.resource,
            self.view, {}, self.directory, self.operation, True)
        self.job.yielded = True

    def op(self):
        return code_service.operation(self.session, self.operation)

    def busy(self):
        return workbench.Problem("code_busy", "write temporarily unavailable", 409)

    def assert_completed_once(self):
        op = self.op()
        self.assertEqual(op["state"], "completed")
        self.assertEqual(op["result"]["output"], "shell output")
        self.assertTrue(op["backgroundPublished"])
        self.assertIsNone(project_processes.unconfirmed_receipt(self.session, self.operation))
        retained = project_transaction.View.load(self.store, self.view.marker.stem)
        self.assertEqual(retained.record["backgroundShells"], {"other-job": self.owner})
        self.assertEqual(retained.read("result.txt", 0, 6), b"staged")
        self.assertFalse((self.project / "result.txt").exists())
        events = [json.loads(line) for line in (self.directory / "events.jsonl").read_text("utf-8").splitlines()]
        self.assertEqual(sum(event.get("operationId") == self.operation for event in events), 1)

    def test_one_busy_write_retries_receipt_and_preserves_the_other_job(self):
        original = code_service.finish

        def write(*args, **kwargs):
            if finish.call_count == 1:
                raise self.busy()
            return original(*args, **kwargs)

        with patch.object(code_service, "finish", side_effect=write) as finish:
            self.job.finish(dict(ok=True, exitCode=0, output="shell output"))
            self.assertEqual(finish.call_count, 2)
        self.assert_completed_once()

    def test_persistent_busy_returns_unknown_then_recovers_without_restarting(self):
        with patch.object(code_service, "finish", side_effect=self.busy()), self.assertWarnsRegex(
                RuntimeWarning, "code_busy"):
            self.job.finish(dict(ok=True, exitCode=0, output="shell output"))
        self.assertTrue(self.job.done.is_set())
        self.assertEqual(self.op()["state"], "running")
        receipt = project_processes.value(self.session, self.op())
        self.assertEqual(receipt["operationId"], self.operation)
        self.assertEqual(receipt["code"], "shell_receipt_unconfirmed")
        self.assertEqual(receipt["execution"], {"state": "unknown", "exitCode": 0})
        self.assertIn(self.operation, self.view.record["backgroundShells"])

        with patch.object(project_processes.project_shell, "_run") as launch:
            project_processes.recover()
            project_processes.recover()
        launch.assert_not_called()
        self.assert_completed_once()

    def test_terminal_result_is_visible_after_publication_and_cannot_be_overwritten(self):
        publish = check_sessions.publish_result

        def publish_after_draft_release(*args):
            draft = project_transaction.View.load(self.store, self.view.marker.stem)
            self.assertNotIn(self.operation, draft.record["backgroundShells"])
            self.assertIsNone(project_processes.awaited_receipt(self.session, self.op()))
            return publish(*args)

        with patch.object(check_sessions, "publish_result", side_effect=publish_after_draft_release):
            self.job.finish(dict(ok=True, exitCode=0, output="shell output"))
        original = self.op()
        self.assertEqual(project_processes.awaited_receipt(self.session, original), original["result"])
        code_service.finish(self.session, self.operation, "unknown", {"ok": False}, only_running=True)
        self.assertEqual(self.op(), original)
        self.assert_completed_once()

    def test_abandoned_owner_without_terminal_checkpoint_keeps_draft(self):
        with patch.object(workbench.RT, "identity", return_value=None), patch.object(
                workbench, "shell_process_for_action", return_value={"id": "original-process", "exitCode": 0}):
            project_processes.recover()
        receipt = self.op()["result"]
        self.assertEqual(receipt["operationId"], self.operation)
        self.assertEqual(receipt["execution"], {"state": "unknown", "exitCode": 0})
        still_held = project_transaction.View.load(self.store, self.view.marker.stem)
        self.assertIn(self.operation, still_held.record["backgroundShells"])
        self.assertFalse((self.project / "result.txt").exists())
