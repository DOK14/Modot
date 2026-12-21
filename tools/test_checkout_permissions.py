"""Project checkout access follows the conversation preset, including persisted projects."""
import os
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from bin import server
from loop import code_service, permissions, project_shell, project_task_view, projects, workbench as W
from loop.tools import current_call, reset_call, set_call
from tools.test_conversations import ConversationFixture


class CheckoutPermissions(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.folder = self.root / "existing-project"
        self.folder.mkdir()
        (self.folder / "existing.txt").write_text("original", encoding="utf8")
        status, project = W.handle("POST", "/api/v2/projects", {}, {"path": str(self.folder), "confirm": True}, self.sv)
        self.assertEqual(status, 200, project)
        self.pid = project["id"]
        self.rid = project["folderResourceId"]
        self.assertFalse(project["resources"][self.rid]["write"])
        self.assertFalse(project["resources"][self.rid]["execute"])

    def chat(self, mode="ask", sandbox_draft=False):
        status, thread = self.call(
            "POST",
            body=dict(
                projectId=self.pid,
                permissionMode=mode,
                confirmFullAccess=mode == "full",
                sandboxDraft=sandbox_draft,
            ),
        )
        self.assertEqual(status, 200, thread)
        return thread["id"]

    def start(self, ident):
        def launched(directory, text, min_reads, min_chars, max_turns, images, ctx, crew, policy, execution_config, **kwargs):
            return 200, {"policy": policy}
        with (patch.object(self.sv, "_continue", server._continue),
              patch.object(server, "_active_proc", return_value=None),
              patch.object(server, "_continue_unlocked", side_effect=launched)):
            status, result = self.call("POST", "/" + ident + "/send", {"text": "Inspect the selected project."})
        self.assertEqual(status, 200, result)
        return result["policy"]

    @contextmanager
    def owner(self, ident):
        run = uuid4().hex
        permissions.freeze(run, ident)
        token = set_call(dict(sessionId=ident, runId=run, actionId=uuid4().hex, nativeExecutor=True, role="executor"))
        try:
            yield W.workspace(projects.conversation(ident)["workspaceId"])["path"]
        finally:
            reset_call(token)

    def grant(self, rid, permission, **flags):
        route = f"/api/v2/projects/{self.pid}/resources/{rid}/permission"
        status, result = W.handle("POST", route, {}, dict(permission=permission, confirm=True, **flags), self.sv)
        self.assertEqual(status, 200, result)

    def test_open_existing_project_in_each_preset(self):
        for mode in ("ask", "auto", "full"):
            with self.subTest(mode=mode, sandbox_draft=False):
                ident = self.chat(mode, sandbox_draft=False)
                self.assertEqual(self.start(ident), "workspace")
                with self.owner(ident) as root:
                    for capability in (None, "write", "execute"):
                        code_service.context_resource(root, self.rid, capability)
                    result = code_service.invoke(root, "write", self.rid, relative_path=mode + "-direct.md", create=True, text=mode)
                    self.assertTrue(result["ok"], result)
                    self.assertFalse(result.get("staged"))
                    self.assertTrue((self.folder / (mode + "-direct.md")).exists())
                    page = code_service.invoke(root, "inspect", self.rid, relative_path=mode + "-direct.md")
                    self.assertEqual(page.get("text"), mode, page)
                self.assertIn(str(self.folder), code_service.selected_write_paths(ident))
            with self.subTest(mode=mode, sandbox_draft=True):
                ident = self.chat(mode, sandbox_draft=True)
                self.assertEqual(self.start(ident), "workspace")
                with self.owner(ident) as root:
                    for capability in (None, "write", "execute"):
                        code_service.context_resource(root, self.rid, capability)
                    result = code_service.invoke(root, "write", self.rid, relative_path=mode + "-staged.md", create=True, text=mode)
                    self.assertTrue(result["ok"], result)
                    self.assertTrue(result["staged"])
                    self.assertFalse((self.folder / (mode + "-staged.md")).exists())
                    page = code_service.invoke(root, "inspect", self.rid, relative_path=mode + "-staged.md")
                    self.assertEqual(page.get("text"), mode, page)
                    project_task_view.settle(ident, current_call()["runId"], "paused")
                self.assertIn(str(self.folder), code_service.selected_write_paths(ident))
        stored = projects.project(self.pid)["resources"][self.rid]
        self.assertFalse(stored["write"])
        self.assertFalse(stored["execute"])

    def test_terminal_in_project_subdirectory_uses_the_selected_draft(self):
        nested = self.folder / "tests"
        nested.mkdir()
        source = nested / "subject.txt"
        source.write_text("original", encoding="utf8")
        ident = self.chat("full", sandbox_draft=True)
        self.start(ident)
        with self.owner(ident) as root:
            self.addCleanup(project_task_view.settle, ident, current_call()["runId"], "paused")
            opened = code_service.invoke(root, "inspect", None, path=str(source))
            staged = code_service.invoke(root, "write", None, path=str(source), text="draft",
                                         expected_revision=opened["revision"])
            self.assertTrue(staged["staged"], staged)
            self.assertEqual(source.read_text(encoding="utf8"), "original")
            argv = ["python", "-c", (
                "from pathlib import Path; "
                "assert Path.cwd().name == 'tests'; "
                "assert Path('subject.txt').read_text(encoding='utf8') == 'draft'; "
                "Path('marker.txt').write_text('staged', encoding='utf8')"
            )]
            result = project_shell.run(root, argv=argv, timeout=30, cwd=str(nested))
            self.assertTrue(result["ok"], result)
            backend = "appcontainer" if os.name == "nt" else "seatbelt" if sys.platform == "darwin" else "bubblewrap"
            self.assertEqual(result["isolation"], backend + "-project-overlay")
            self.assertIn("tests/marker.txt", result["stagedFiles"])
            self.assertFalse((nested / "marker.txt").exists())

    def test_terminal_in_project_subdirectory_uses_its_host_directory_without_draft(self):
        nested = self.folder / "tests"
        nested.mkdir()
        ident = self.chat("full", sandbox_draft=False)
        self.start(ident)
        with self.owner(ident) as root:
            argv = [sys.executable, "-c", "from pathlib import Path; print('HOST_CWD:' + Path.cwd().name)"]
            with patch.dict(os.environ, HARNESS_DATA=str(self.root)):
                result = project_shell.run(root, argv=argv, timeout=10, cwd=str(nested))
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["isolation"], "host-full-access")
            self.assertIn("HOST_CWD:tests", result["output"])

    def test_unbound_directory_does_not_fall_back_to_direct_writes_in_draft_mode(self):
        external = self.root / "unbound"
        external.mkdir()
        source = external / "example.txt"
        source.write_text("original", encoding="utf8")
        ident = self.chat("full", sandbox_draft=True)
        self.start(ident)
        with self.owner(ident) as root:
            self.assertEqual(code_service.invoke(root, "inspect", None, path=str(source))["text"], "original")
            with self.assertRaises(W.Problem) as file_error:
                code_service.invoke(root, "write", None, path=str(source), text="changed")
            self.assertEqual(file_error.exception.code, "sandbox_draft_scope")
            with self.assertRaises(W.Problem) as shell_error:
                project_shell.run(root, argv=["python", "--version"], cwd=str(external))
            self.assertEqual(shell_error.exception.code, "sandbox_draft_scope")
            self.assertEqual(source.read_text(encoding="utf8"), "original")

    def test_legacy_primary_directory_switch_cannot_override_any_preset(self):
        for mode in ('ask', 'auto', 'full'):
            with self.subTest(mode=mode):
                W.change_registry(lambda db: db['projects'][self.pid]['resources'][self.rid].update(
                    permission='none', permissionAt=123, write=False, execute=False))
                ident = self.chat(mode)
                self.assertEqual(self.start(ident), 'workspace')
                with self.owner(ident) as root:
                    before = projects.scope(ident)['revision']
                    for legacy in ('none', 'read'):
                        self.grant(self.rid, legacy)
                        for capability in (None, 'write', 'execute'):
                            code_service.context_resource(root, self.rid, capability)
                        self.assertEqual(projects.scope(ident)['revision'], before)
                        self.assertIn(self.rid, projects.history_read_resources(ident))

    def test_only_selected_checkout_inherits_and_additional_directory_keeps_explicit_grants(self):
        ident = self.chat()
        extra = self.root / "additional"
        extra.mkdir()
        status, linked = W.handle("POST", f"/api/v2/projects/{self.pid}/resources", {},
                                  dict(path=str(extra), kind="code"), self.sv)
        self.assertEqual(status, 200, linked)
        other = linked["id"]
        self.grant(other, "read", execute=True)
        checkout = self.root / "checkout"
        checkout.mkdir()
        binding = dict(id="active-worktree", projectId=self.pid, sourcePath=str(self.folder),
                       path=str(checkout), active=True, used=True)
        W.change_registry(lambda db: db["threads"][ident].update(codeWorktrees={self.rid: binding}))
        projects.set_scope(ident, dict(projectId=self.pid, resourceIds=[self.rid, other]), self.sv)
        self.assertEqual(self.start(ident), "workspace")
        with self.owner(ident) as root:
            for capability in ("write", "execute"):
                _, target, _, _ = code_service.context_resource(root, binding["id"], capability)
                self.assertEqual(Path(target["path"]), checkout)
                with self.assertRaises(W.Problem):
                    code_service.context_resource(root, self.rid, capability)
            code_service.context_resource(root, other, "execute")
            with self.assertRaises(W.Problem):
                code_service.context_resource(root, other, "write")
            self.grant(self.rid, "none")
            code_service.context_resource(root, binding["id"], "execute")
            code_service.context_resource(root, other, "execute")

    def test_old_snapshot_only_acquires_access_on_a_new_run(self):
        ident = self.chat()
        old = {"projectId": self.pid, "resources": [dict(id=self.rid, path=str(self.folder), permission="read",
                                                          write=False, execute=False)]}
        W.change_registry(lambda db: db["threads"][ident].update(resourceSnapshot=old))
        with self.owner(ident) as root:
            with self.assertRaises(W.Problem):
                code_service.context_resource(root, self.rid, "write")
        self.assertEqual(self.start(ident), "workspace")
        with self.owner(ident) as root:
            code_service.context_resource(root, self.rid, "write")

    def test_stale_checkbox_request_does_not_change_the_existing_grant(self):
        ident = self.chat()
        self.start(ident)
        recorded = projects.scope(ident)["checkoutAccess"]
        self.grant(self.rid, "read", write=True, execute=True)
        stored = projects.project(self.pid)["resources"][self.rid]
        self.assertFalse(stored["write"])
        self.assertFalse(stored["execute"])
        self.assertEqual(projects.scope(ident)["checkoutAccess"], recorded)
        with self.owner(ident) as root:
            code_service.context_resource(root, self.rid, "write")

    def test_archiving_keeps_authorized_history_readable_without_inheriting_writes(self):
        W.change_registry(lambda db: db['projects'][self.pid]['resources'][self.rid].update(permission='none'))
        ident = self.chat()
        self.start(ident)
        W.change_registry(lambda db: db["threads"][ident].update(archived=True))
        self.assertIn(self.rid, projects.history_read_resources(ident))
        self.assertIsNotNone(projects.retained_code(ident, self.rid))
        with self.owner(ident) as root:
            code_service.context_resource(root, self.rid)
            with self.assertRaises(W.Problem):
                code_service.context_resource(root, self.rid, "write")

    def test_no_inherited_access_in_readonly_or_delegated_scope(self):
        ident = self.chat("full")
        for flag in ("readonlyEvidence", "subtaskOf", "scheduledPlanId", "archived", "activeDelegation"):
            with self.subTest(flag=flag):
                thread = dict(projects.conversation(ident), **{flag: True})
                self.assertFalse(projects._scope(thread).get("checkoutAccess"))
        projects.set_scope(ident, dict(projectId=self.pid, resourceIds=[]), self.sv)
        self.assertEqual(self.start(ident), "readonly")

    def test_active_run_reserves_inherited_checkout(self):
        ident = self.chat()
        self.start(ident)
        with patch.object(W.RT, "status", return_value={"active": True}):
            with self.assertRaises(W.Problem) as blocked:
                W.guard_workspace_writer(self.folder, self.sv)
        self.assertEqual(blocked.exception.code, "writer_busy")
