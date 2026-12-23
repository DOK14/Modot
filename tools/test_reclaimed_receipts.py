"""Read back retained receipts after retiring a real automatic Git checkout."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from uuid import uuid4

from loop import checkout_reclaim, code_service, conversation_history, evidence, permissions, projects
from loop import project_task_view, project_work, workbench as W
from loop.session import Session
from loop.tools import reset_call, set_call
from tools.test_checkout_reclaim import commit, git
from tools.test_conversations import ConversationFixture


class RetiredReceiptTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, GIT_CONFIG_COUNT="0", GIT_CONFIG_NOSYSTEM="1",
                                     GIT_CONFIG_GLOBAL=str(self.root / "empty.gitconfig")))
        self.enterContext(patch.object(W.P, "data_root", return_value=self.root / "profile"))
        self.enterContext(patch.object(code_service.RuntimeView, "_resolve_sid", side_effect=self.sv._resolve_sid))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "dev")
        (self.repo / "base.txt").write_bytes(b"original")
        commit(self.repo, "base")
        status, project = W.handle("POST", "/api/v2/projects", {}, dict(path=str(self.repo), confirm=True), self.sv)
        self.assertEqual(status, 200, project)
        self.pid, self.origin = project["id"], project["folderResourceId"]

    def chat(self, draft=False):
        status, chat = self.call("POST", body=dict(projectId=self.pid, permissionMode="auto", sandboxDraft=draft))
        self.assertEqual(status, 200, chat)
        return chat["id"]

    @contextmanager
    def executor(self, ident, tool):
        projects.snapshot(ident)
        run = uuid4().hex
        permissions.freeze(run, ident)
        actor = dict(sessionId=ident, runId=run, actionId=uuid4().hex, role="executor",
                     tool=tool, nativeExecutor=True)
        token = set_call(actor)
        try:
            yield W.workspace(projects.conversation(ident)["workspaceId"])["path"], actor
        finally:
            reset_call(token)

    def get(self, ident, path, expected=200, **query):
        status, result = W.handle("GET", "/api/v2/conversations/threads/" + ident + "/" + path,
                                  {k: [v] for k, v in query.items()}, {}, self.sv)
        self.assertEqual(status, expected, result)
        return result

    def retire(self, ident):
        active = projects.scope(ident)["resources"][0]
        tree = Path(active["path"])
        self.assertTrue(tree.is_relative_to(self.root) and tree != self.repo)
        commit(tree, "finish")
        git(self.repo, "merge", "--ff-only", git(tree, "branch", "--show-current"))
        self.assertEqual(checkout_reclaim.sweep(self.sv), [active["id"]])
        self.assertFalse(tree.exists())
        return active

    def revoke(self, ident):
        status, result = self.call("POST", "/" + ident + "/scope", dict(projectId=self.pid, resourceIds=[]))
        self.assertEqual(status, 200, result)

    def test_action_version_and_peer_lookup_survive_reclaim_without_live_access(self):
        owner, peer = self.chat(), self.chat()
        with self.executor(owner, "write_project_file") as (root, actor):
            result = code_service.invoke(root, "write", self.origin, create=True, relative_path="result.txt", text="first")
            self.assertTrue(result.get("ok"), result)
            action = actor["actionId"]
            session = Session(self.root / owner)
            session.emit("action", action_id=action, run_id=actor["runId"], role="executor", tool=actor["tool"],
                         args=dict(resource_id=self.origin, relative_path="result.txt"), state="completed",
                         outputEvidence=evidence.capture(session, action, result), impact=evidence.impact(result))
        change = "changes/" + result["changeId"]
        raw = "evidence/" + action + "/output"
        original = self.get(owner, raw)["text"]
        old = self.retire(owner)
        (self.repo / "result.txt").write_text("different")
        self.assertEqual(self.get(owner, raw)["text"], original)
        detail = self.get(owner, change)
        self.assertEqual(self.get(owner, change + "/files/0", view="after", revision=detail["revision"])["text"], "first")
        self.assertEqual(self.get(owner, "changes")["changes"][0]["access"], "readable")
        with self.executor(peer, "read_action_evidence") as (root, _):
            hit, = conversation_history.search(root, conversation_id=owner, contains=action)["items"]
            self.assertEqual(evidence.tool_read(root, **hit["read"]["arguments"])["text"], original)
        with self.executor(owner, "read_action_evidence") as (root, _):
            self.assertEqual(evidence.tool_read(root, action)["text"], original)
            with self.assertRaises(W.Problem):
                code_service.context_resource(root, old["id"], "write")
            denied = code_service.invoke(root, "inspect", old["id"], relative_path="result.txt")
            self.assertFalse(denied.get("ok"), denied)
        status, _ = self.call("POST", "/" + owner + "/worktree-session",
                              dict(operation="select", resourceId=self.origin, checkoutId=old["id"]))
        self.assertEqual(status, 404)
        self.assertFalse(Path(old["path"]).exists())
        with self.executor(owner, "write_project_file") as (root, _):
            next_write = code_service.invoke(root, "write", self.origin, create=True,
                                             relative_path="next.txt", text="next")
            self.assertTrue(next_write.get("ok"), next_write)
            self.assertNotEqual(next_write["checkout"]["resourceId"], old["id"])
            self.assertEqual(evidence.tool_read(root, action)["text"], original)
        self.assertFalse(Path(old["path"]).exists())
        self.assertFalse((self.repo / "next.txt").exists())
        self.revoke(owner)
        self.get(owner, change, 403)
        self.get(owner, raw, 403)
        with self.executor(peer, "read_action_evidence") as (root, _):
            with self.assertRaises(W.Problem):
                evidence.tool_read(root, action, conversation_id=owner)

    def test_only_owner_can_open_separate_output_and_no_rollback_is_revived(self):
        owner, peer = self.chat(draft=True), self.chat()
        with self.executor(owner, "write_project_file") as (root, actor):
            result = code_service.invoke(root, "write", self.origin, create=True, relative_path="staged.txt", text="base")
            self.assertTrue(result.get("staged"), result)
            active = projects.scope(owner)["resources"][0]
            output = project_work.output_directory(project_task_view.lookup(owner, active["id"]))
            (output / "report.txt").write_bytes(b"complete")
            receipt, = project_task_view.settle(owner, actor["runId"], "success")
            self.assertEqual(receipt["state"], "published", receipt)
        route = "project-work/outputs/" + output.name
        self.retire(owner)
        panel = self.get(owner, "project-work")
        self.assertEqual(panel["rollbacks"], [])
        self.assertEqual([r["names"] for r in panel["outputs"]], [["report.txt"]])
        self.assertEqual(Path(self.get(owner, route)["directory"]), output)
        self.assertEqual((output / "report.txt").read_bytes(), b"complete")
        self.get(peer, route, 403)
        status, _ = self.call("POST", "/" + owner + "/project-work/rollbacks/" + receipt["rollbackId"],
                              dict(action="rollback", confirm=True))
        self.assertEqual(status, 403)
        self.assertEqual((self.repo / "staged.txt").read_bytes(), b"base")
        self.revoke(owner)
        self.get(owner, route, 403)
        self.assertEqual(self.get(owner, "project-work")["outputs"], [])
