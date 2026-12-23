"""交接提交与工作位置选择器共用同一份会话检出状态。"""
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from loop import code_service, permissions, projects, workbench as W
from loop.tools import reset_call, set_call
from tools.test_conversations import ConversationFixture


class HandoffTests(ConversationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1",
                                     GIT_CONFIG_GLOBAL=str(self.root / "empty.gitconfig")))
        self.enterContext(patch.object(W.P, "data_root", return_value=self.root / "data"))
        self.repo = self.repository("main")
        _, project = projects.route("POST", ["projects"], dict(path=str(self.repo), confirm=True))
        self.origin = project["folderResourceId"]
        _, thread = self.call("POST", body=dict(projectId=project["id"], worktreeMode="auto"))
        self.chat = thread["id"]
        self.suffix = "/" + self.chat + "/worktree-session"

    def repository(self, name):
        path = self.root / name
        path.mkdir()
        ws = dict(path=str(path))
        W.git(ws, ["init", "-b", "dev"])
        W.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "commit", "--allow-empty", "-m", "initial"])
        return path

    def view(self, origin, *, preview=False, setup_source=None):
        query = dict(resource=[origin])
        if setup_source:
            query["setupSource"] = [setup_source]
        if not preview:
            query["view"] = ["choices"]
        status, result = W.handle("GET", "/api/v2/conversations/threads" + self.suffix, query, {}, self.sv)
        self.assertEqual(status, 200, result)
        return result

    def change(self, origin, **body):
        status, result = self.call("POST", self.suffix, dict(resourceId=origin, **body))
        self.assertEqual(status, 200, result)
        return result

    def handoff(self, origin, **options):
        plan = self.view(origin, preview=True)
        self.assertEqual(plan["blocked"], [])
        result = self.change(origin, token=plan["token"], confirm=True, **options)
        self.assertEqual(result["state"], "switched")
        return self.view(origin)

    def test_waiting_project_peer_does_not_block_handoff_in_either_direction(self):
        project = projects.conversation(self.chat)["projectId"]
        status, peer = self.call("POST", body=dict(projectId=project, worktreeMode="local"))
        self.assertEqual(status, 200, peer)
        directory = self.root / peer["id"]
        W.RT.register(directory, os.getpid())
        projects.snapshot(peer["id"])
        moved = self.handoff(self.origin)
        checkout = next(item for item in moved["items"] if item["id"] == moved["current"])
        (Path(checkout["path"]) / "from-tree.txt").write_text("ready")
        W.git(checkout, ["add", "from-tree.txt"])
        W.git(checkout, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                         "commit", "-m", "from peer tree"])
        self.assertEqual(self.handoff(self.origin)["current"], self.origin)
        self.assertEqual((self.repo / "from-tree.txt").read_text(), "ready")
        self.assertTrue(W.RT.status(directory)["active"])
        self.assertEqual(projects.conversation(peer["id"])["worktreeMode"], "local")

    def test_environment_scripts_follow_chat_permission_instead_of_default(self):
        project = projects.conversation(self.chat)["projectId"]
        status, config = self.call("POST", "/" + self.chat + "/local-environment", dict(
            resourceId=self.origin, operation="save", confirm=True, setup="echo setup",
            actions=[dict(name="check", script="echo action")], revision="empty"))
        self.assertEqual(status, 200, config)
        for default, mode in (("full", "ask"), ("ask", "full")):
            with self.subTest(default=default, chat=mode):
                permissions.change_preset(dict(mode=default, confirm=True,
                                               expectedRevision=permissions.default_profile()["revision"]))
                status, chat = self.call("POST", body=dict(projectId=project, permissionMode=mode,
                                         confirmFullAccess=mode == "full", sandboxDraft=True))
                self.assertEqual(status, 200, chat)
                base = "/" + chat["id"]
                path = base + "/worktree-session"
                status, plan = W.handle("GET", "/api/v2/conversations/threads" + path,
                                        dict(resource=[self.origin]), {}, self.sv)
                self.assertEqual(status, 200, plan)
                launches = []

                def observe(workspace, command):
                    launches.append((command[-1], permissions.call_session(), permissions.effective_sandbox()))
                    return dict(id=uuid4().hex)

                with patch.object(W, "launch", side_effect=observe):
                    status, result = self.call("POST", path, dict(
                        resourceId=self.origin, confirm=True, token=plan["token"]))
                    self.assertEqual((status, result.get("state")), (200, "setup"), result)
                    self.assertIsNone(permissions.call_session())
                    status, result = self.call("POST", base + "/local-environment", dict(
                        resourceId=self.origin, operation="run", index=0, confirm=True, revision=config["revision"]))
                    self.assertEqual(status, 200, result)
                    self.assertIsNone(permissions.call_session())
                expected = "danger-full-access" if mode == "full" else "workspace-write"
                self.assertEqual(launches, [(script, chat["id"], expected) for script in ("echo setup", "echo action")])

    def test_handoff_rechecks_both_checkout_writers_after_preview(self):
        moved = self.handoff(self.origin)
        plan = self.view(self.origin, preview=True)
        self.assertEqual(plan["blocked"], [])
        for side in ("source", "target"):
            with self.subTest(side=side), W.file_edit_gate(Path(plan[side]) / "in-progress.txt"):
                self.assertTrue(self.view(self.origin, preview=True)["blocked"])
                status, denied = self.call("POST", self.suffix, dict(
                    resourceId=self.origin, token=plan["token"], confirm=True))
                self.assertEqual((status, denied.get("code")), (409, "handoff_changed"), denied)
                self.assertEqual(self.view(self.origin), moved)
        self.assertEqual(self.handoff(self.origin)["current"], self.origin)

    def test_confirming_local_return_keeps_next_write_in_project(self):
        self.handoff(self.origin)
        returned = self.handoff(self.origin)
        self.assertEqual(returned["current"], self.origin)
        projects.snapshot(self.chat)
        run = uuid4().hex
        permissions.freeze(run, self.chat)
        token = set_call(dict(sessionId=self.chat, runId=run, actionId=uuid4().hex,
                              nativeExecutor=True, role="executor"))
        try:
            root = W.workspace(projects.conversation(self.chat)["workspaceId"])["path"]
            saved = code_service.invoke(root, "write", self.origin, relative_path="local.txt",
                                        create=True, text="local")
            self.assertTrue(saved["ok"], saved)
        finally:
            reset_call(token)
        self.assertTrue((self.repo / "local.txt").exists(), saved)
        self.assertEqual(returned["mode"], "local")
        self.assertEqual(self.view(self.origin), returned)

    def test_picker_then_handoff_reuses_one_checkout(self):
        first = self.handoff(self.origin)
        self.change(self.origin, operation="select", checkoutId=self.origin)
        again = self.handoff(self.origin)
        self.assertEqual([item["id"] for item in again["items"]], [self.origin, first["current"]])
        self.assertEqual(again["current"], first["current"])
        self.assertEqual(again["mode"], "manual")

    def configure_setup(self):
        status, result = self.call("POST", "/" + self.chat + "/local-environment", dict(
            resourceId=self.origin, operation="save", confirm=True, setup="echo init", actions=[], revision="empty"))
        self.assertEqual(status, 200, result)

    def test_setup_finishing_during_preview_does_not_leave_a_stale_writer(self):
        self.configure_setup()
        plan = self.view(self.origin, preview=True)
        run = dict(id=uuid4().hex, kind="check", state="running", isolation="host-full-access",
                   pid=os.getpid(), identity=W.RT.identity(os.getpid()))
        with patch.object(W, "launch", return_value=run):
            self.change(self.origin, token=plan["token"], confirm=True)
        run["workspaceId"] = W.register(plan["target"])["id"]
        receipt = W.record_path(run["id"])
        W.atomic_json(receipt, run)
        git_status = W.git_status

        def finish_during_git_status(workspace):
            # 模拟真正的退出回执恰好落在占用检查与读取 Git 状态之间。
            if run["state"] == "running":
                run.update(state="completed", exitCode=0)
                W.atomic_json(receipt, run)
            return git_status(workspace)

        with patch.dict(W._processes, {run["id"]: None}), patch.object(W, "git_status", finish_during_git_status):
            view = self.view(self.origin, preview=True)
        # 运行中的预览会自动刷新。终态预览不能把同一进程的旧占用永久留在确认按钮上。
        if view["process"]["state"] == "running":
            view = self.view(self.origin, preview=True)
        self.assertTrue(view["setupReady"])
        self.assertEqual(view["blocked"], [])
        result = self.change(self.origin, token=view["token"], confirm=True)
        self.assertEqual(result["path"], plan["target"])

    def test_new_setup_copies_once_and_retries_in_the_same_checkout(self):
        self.configure_setup()
        tracked = self.repo / "base.txt"
        tracked.write_text("base")
        (self.repo / ".gitignore").write_text("ignored.txt\n")
        W.git(dict(path=str(self.repo)), ["add", ".gitignore", "base.txt"])
        W.git(dict(path=str(self.repo)), ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                          "commit", "-m", "base"])
        tracked.write_bytes(b"local change\n")
        (self.repo / "new.txt").write_text("new")
        (self.repo / "ignored.txt").write_text("private")
        self.assertTrue(self.view(self.origin, preview=True)["blocked"])
        plan = self.view(self.origin, preview=True, setup_source="current")
        target = Path(plan["target"])
        self.assertFalse(target.exists())
        self.assertEqual((plan["blocked"], plan["setup"]), ([], "echo init"))
        status, denied = self.call("POST", self.suffix, dict(resourceId=self.origin, confirm=True,
                                  token=plan["token"], setupSource="committed"))
        self.assertEqual((status, denied.get("code")), (409, "handoff_changed"))
        self.assertFalse(target.exists())

        def start(preview):
            return self.change(self.origin, token=preview["token"], setupSource=preview["setupSource"], confirm=True)

        failed = dict(id=uuid4().hex, state="completed", exitCode=1, isolation="host-full-access")
        done = dict(failed, id=uuid4().hex, exitCode=0)
        with patch.object(W, "launch", side_effect=[failed, done]) as launch, patch.object(
                W, "process_record", side_effect={run["id"]: run for run in (failed, done)}.get):
            self.assertEqual(start(plan)["state"], "setup")
            self.assertEqual(self.view(self.origin)["current"], self.origin)
            self.assertEqual((target / "base.txt").read_bytes(), tracked.read_bytes())
            self.assertEqual((target / "new.txt").read_text(), "new")
            self.assertFalse((target / "ignored.txt").exists())
            (target / "base.txt").write_text("setup output")
            retry = self.view(self.origin, preview=True)
            self.assertFalse(retry["setupReady"])
            self.assertEqual(start(retry)["state"], "setup")
            ready = self.view(self.origin, preview=True)
            self.assertTrue(ready["setupReady"])
            self.assertEqual(start(ready)["path"], str(target))
            self.assertEqual([args.args[0]["path"] for args in launch.call_args_list], [str(target)] * 2)
            self.assertTrue(self.view(self.origin, preview=True, setup_source="current")["blocked"])
        self.assertEqual(len(self.view(self.origin)["items"]), 2)
        self.assertEqual((target / "base.txt").read_text(), "setup output")
        self.assertEqual(tracked.read_bytes(), b"local change\n")

    def test_committed_setup_leaves_untracked_changes_in_original(self):
        self.configure_setup()
        (self.repo / "new.txt").write_text("local")
        plan = self.view(self.origin, preview=True, setup_source="committed")
        self.assertEqual(plan["blocked"], [])
        result = self.change(self.origin, token=plan["token"], setupSource="committed", confirm=True, skipSetup=True)
        self.assertFalse((Path(result["path"]) / "new.txt").exists())
        self.assertEqual((self.repo / "new.txt").read_text(), "local")

    def test_parking_initialized_tree_does_not_request_setup_again(self):
        self.configure_setup()
        self.assertTrue(self.view(self.origin, preview=True)["needSetup"])
        first = self.handoff(self.origin, skipSetup=True)
        self.change(self.origin, operation="select", checkoutId=self.origin)
        self.assertFalse(self.view(self.origin, preview=True)["needSetup"])
        self.assertEqual(self.handoff(self.origin), first)

    def test_return_from_named_secondary_preserves_primary_auto_and_can_return_to_same_tree(self):
        status, linked = W.handle("POST", "/api/v2/workroom/attach-repository", {}, dict(
            conversationId=self.chat, path=str(self.repository("extra")), confirm=True,
            scopeRevision=projects.scope(self.chat)["revision"]), self.sv)
        self.assertEqual(status, 200, linked)
        extra = linked["resourceId"]
        first = self.change(extra, operation="create", name="另一个任务")
        returned = self.handoff(extra)
        self.assertEqual((returned["current"], returned["mode"]), (extra, "local"))
        self.assertEqual(self.view(self.origin)["mode"], "auto")
        restored = self.handoff(extra)
        self.assertEqual(restored["current"], first["current"])
        self.assertEqual(restored["items"], first["items"])
        self.assertEqual(self.view(self.origin)["mode"], "auto")
