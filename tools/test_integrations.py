"""Integrate all child commits against their actual dirty baseline."""

from pathlib import Path
import unittest
from loop import (
    integrations as I,
    workbench as W,
    projects,
    subtask_snapshot as S,
    subtasks,
)
from loop.tools import set_call, reset_call
from tools.test_conversations import ConversationFixture


class IntegrationTests(ConversationFixture, unittest.TestCase):
    def test_same_head_branch_switch_invalidates_preview(self):
        (self.child / "file.txt").write_text("child change", encoding="utf8")
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        W.safe_git(self.ws, ["switch", "-c", "agent/another-target"])
        with self.assertRaises(W.Problem) as error:
            I.apply(
                self.parent["id"],
                plan["id"],
                self.private_root,
                self.sv,
                expected_hash=plan["planHash"],
            )
        self.assertEqual(error.exception.code, "branch_changed")
        self.assertEqual((self.source / "file.txt").read_text(), self.base)

    def test_model_preview_cannot_use_grants_absent_from_running_snapshot(self):
        url = (
            "/api/v2/projects/"
            + projects.conversation(self.parent["id"])["projectId"]
            + "/resources/"
            + self.resource["id"]
            + "/permission"
        )
        W.handle("POST", url, {}, dict(permission="none"), self.sv)
        projects.snapshot(self.parent["id"])
        W.handle(
            "POST",
            url,
            {},
            dict(permission="read", write=True, execute=True, confirm=True),
            self.sv,
        )
        (self.child / "file.txt").write_text("child change", encoding="utf8")
        # The human can preview live grants; the running model cannot adopt them.
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        for operation, body in [
            ("prepare", dict(task_id=self.task, resource_id=self.resource["id"])),
            ("file", dict(plan_id=plan["id"], index=0)),
        ]:
            result = I.tool(self.private_root, operation, **body)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "resource_denied")

    def test_view_does_not_trust_recorded_pass_without_its_original_evidence(self):
        (self.child / "file.txt").write_text("child change", encoding="utf8")
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        result = I.apply(
            self.parent["id"],
            plan["id"],
            self.private_root,
            self.sv,
            expected_hash=plan["planHash"],
        )
        result["targetCheck"] = dict(
            status="passed", proof=dict(actionId="a" * 32, evidenceRevision="missing")
        )
        I.save(result)
        self.assertEqual(
            I.view(self.parent["id"], plan["id"], self.sv)["targetCheck"]["status"],
            "unknown",
        )

    def test_already_deleted_target_is_satisfied_without_replaying_delete(self):
        (self.child / "file.txt").unlink()
        (self.source / "file.txt").unlink()
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        self.assertEqual(plan["conflicts"], 0)
        result = I.apply(
            self.parent["id"],
            plan["id"],
            self.private_root,
            self.sv,
            expected_hash=plan["planHash"],
        )
        self.assertEqual(result["state"], "needs_check")
        self.assertEqual(result["alreadyPresent"], ["file.txt"])
        self.assertFalse((self.source / "file.txt").exists())

    def setUp(self):
        super().setUp()
        _, self.parent = self.call("POST")
        _, child = self.call("POST")
        _, p = W.handle(
            "POST", "/api/v2/projects", {}, dict(name="integration"), self.sv
        )
        self.source = self.root / "source"
        self.source.mkdir()
        self.ws = W.register(str(self.source))
        for args in (
            ["init", "-b", "agent/target"],
            ["config", "user.name", "Test"],
            ["config", "user.email", "test@example.invalid"],
        ):
            W.safe_git(self.ws, args)
        self.base = "".join(f"line {i}\n" for i in range(30))
        (self.source / "file.txt").write_text(self.base, encoding="utf8")
        (self.source / ".gitignore").write_text(".env\n", encoding="utf8")
        W.safe_git(self.ws, ["add", "."])
        W.safe_git(self.ws, ["commit", "-m", "base"])
        _, self.resource = W.handle(
            "POST",
            "/api/v2/projects/" + p["id"] + "/resources",
            {},
            dict(path=str(self.source), kind="code"),
            self.sv,
        )
        W.handle(
            "POST",
            "/api/v2/projects/"
            + p["id"]
            + "/resources/"
            + self.resource["id"]
            + "/permission",
            {},
            dict(permission="read", write=True, execute=True, confirm=True),
            self.sv,
        )
        projects.set_scope(
            self.parent["id"],
            dict(projectId=p["id"], resourceIds=[self.resource["id"]]),
            self.sv,
        )
        projects.snapshot(self.parent["id"])
        self.task = "a" * 32
        snap = S.create(self.ws, self.task, W.current_revision(self.ws))
        self.child_ws = W.register(snap["path"])
        self.child = Path(snap["path"])
        W.atomic_json(
            self.sv._resolve_sid(child["id"]) / "runtime.json",
            dict(run_id="c" * 32, state="completed"),
        )
        self.addCleanup(
            lambda: W.safe_git(
                self.ws, ["worktree", "remove", "--force", snap["path"]], check=False
            )
        )
        subtasks.save(
            dict(
                id=self.task,
                parentId=self.parent["id"],
                parentRunId="b" * 32,
                childId=child["id"],
                state="completed",
                kind="code",
                resources=[dict(self.resource, path=str(self.source))],
                snapshot=snap,
                childRunId="c" * 32,
            )
        )
        root = W.workspace(W.registry()["threads"][self.parent["id"]]["workspaceId"])[
            "path"
        ]
        self.private_root = root
        token = set_call(
            dict(
                sessionId=self.parent["id"],
                runId="b" * 32,
                actionId="d" * 32,
                tool="apply_subtask_integration",
            )
        )
        self.addCleanup(reset_call, token)

    def test_all_commits_and_dirty_changes_merge_then_require_new_target_check(self):
        changed = self.base.replace("line 1\n", "child line 1\n")
        (self.child / "file.txt").write_text(changed, encoding="utf8")
        W.safe_git(self.child_ws, ["add", "."])
        W.safe_git(
            self.child_ws,
            [
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "one",
            ],
        )
        (self.child / "extra.txt").write_text("second commit", encoding="utf8")
        W.safe_git(self.child_ws, ["add", "."])
        W.safe_git(
            self.child_ws,
            [
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-m",
                "two",
            ],
        )
        (self.child / "dirty.txt").write_text("uncommitted output", encoding="utf8")
        (self.source / "file.txt").write_text(
            self.base.replace("line 28\n", "target line 28\n"), encoding="utf8"
        )
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        self.assertEqual(len(plan["files"]), 3)
        self.assertEqual(len(plan["commits"]), 2)
        self.assertEqual(plan["conflicts"], 0)
        result = I.apply(
            self.parent["id"],
            plan["id"],
            self.private_root,
            self.sv,
            expected_hash=plan["planHash"],
        )
        self.assertEqual(result["state"], "needs_check")
        self.assertEqual(
            (self.source / "file.txt").read_text(encoding="utf8"),
            changed.replace("line 28\n", "target line 28\n"),
        )
        self.assertEqual((self.source / "extra.txt").read_text(), "second commit")
        self.assertEqual((self.source / "dirty.txt").read_text(), "uncommitted output")

    def test_conflict_requires_human_choice_and_target_change_invalidates_preview(self):
        (self.child / "file.txt").write_text(
            self.base.replace("line 1\n", "CHILD\n"), encoding="utf8"
        )
        (self.source / "file.txt").write_text(
            self.base.replace("line 1\n", "TARGET\n"), encoding="utf8"
        )
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        self.assertEqual(plan["conflicts"], 1)
        with self.assertRaises(W.Problem):
            I.apply(
                self.parent["id"],
                plan["id"],
                self.private_root,
                self.sv,
                expected_hash=plan["planHash"],
            )
        with self.assertRaises(W.Problem):
            I.resolve(
                self.parent["id"],
                plan["id"],
                dict(
                    path="file.txt",
                    choice="source",
                    reason="明确选择子目标",
                    expectedHash="stale",
                ),
                self.sv,
            )
        plan = I.resolve(
            self.parent["id"],
            plan["id"],
            dict(
                path="file.txt",
                choice="source",
                reason="明确选择子目标",
                expectedHash=plan["planHash"],
            ),
            self.sv,
        )
        self.assertEqual(plan["files"][0]["choice"]["actor"], "user")
        (self.source / "advanced.txt").write_text("external edit", encoding="utf8")
        with self.assertRaises(W.Problem) as error:
            I.apply(
                self.parent["id"],
                plan["id"],
                self.private_root,
                self.sv,
                expected_hash=plan["planHash"],
            )
        self.assertEqual(error.exception.code, "revision_conflict")
        self.assertIn("TARGET", (self.source / "file.txt").read_text())
        newer = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        newer = I.resolve(
            self.parent["id"],
            newer["id"],
            dict(
                path="file.txt",
                choice="manual",
                text=self.base.replace("line 1\n", "HUMAN CHOICE\n"),
                reason="保留需要的方案",
                expectedHash=newer["planHash"],
            ),
            self.sv,
        )
        I.apply(
            self.parent["id"],
            newer["id"],
            self.private_root,
            self.sv,
            expected_hash=newer["planHash"],
        )
        self.assertIn("HUMAN CHOICE", (self.source / "file.txt").read_text())

    def test_partial_abort_preserves_applied_files_and_new_preview_can_continue(self):
        from loop.tools import set_stop

        (self.child / "a.txt").write_text("first file", encoding="utf8")
        (self.child / "z.txt").write_text("last file", encoding="utf8")
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        count = 0

        def stop():
            nonlocal count
            count += 1
            return count > 1

        old = set_stop(stop)
        try:
            with self.assertRaises(W.Problem):
                I.apply(
                    self.parent["id"],
                    plan["id"],
                    self.private_root,
                    self.sv,
                    expected_hash=plan["planHash"],
                )
        finally:
            set_stop(old)
        partial = I.load(self.parent["id"], plan["id"])
        self.assertEqual(partial["state"], "partial")
        self.assertEqual(partial["applied"], ["a.txt"])
        aborted = I.abort(
            self.parent["id"],
            plan["id"],
            dict(expectedHash=partial["planHash"], reason="改为核对后续接"),
            self.sv,
        )
        self.assertEqual(aborted["state"], "aborted")
        self.assertEqual((self.source / "a.txt").read_text(), "first file")
        self.assertFalse((self.source / "z.txt").exists())
        with self.assertRaises(W.Problem):
            I.apply(
                self.parent["id"],
                plan["id"],
                self.private_root,
                self.sv,
                expected_hash=plan["planHash"],
            )
        newer = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        I.apply(
            self.parent["id"],
            newer["id"],
            self.private_root,
            self.sv,
            expected_hash=newer["planHash"],
        )
        self.assertEqual((self.source / "z.txt").read_text(), "last file")

    def test_delete_and_recycle_preserve_delivery_and_refuse_active_process(self):
        import sys
        import time
        import zipfile

        (self.child / "file.txt").unlink()
        (self.child / "new.txt").write_text("preserve this output", encoding="utf8")
        revision = W.current_revision(self.child_ws)
        with self.assertRaises(W.Problem):
            I.recycle(
                self.parent["id"],
                self.task,
                dict(
                    confirm=True,
                    expectedRevision=revision,
                    expectedBranch=W.git_status(self.child_ws)["branch"],
                    expectedHead=W.git_status(self.child_ws)["head"],
                ),
                self.sv,
            )
        plan = I.prepare(self.parent["id"], self.task, self.resource["id"], self.sv)
        I.apply(
            self.parent["id"],
            plan["id"],
            self.private_root,
            self.sv,
            expected_hash=plan["planHash"],
        )
        self.assertFalse((self.source / "file.txt").exists())
        process = W.launch(
            self.child_ws, [sys.executable, "-c", "import time;time.sleep(30)"]
        )
        try:
            with self.assertRaises(W.Problem) as error:
                I.recycle(
                    self.parent["id"],
                    self.task,
                    dict(
                        confirm=True,
                        expectedRevision=revision,
                        expectedBranch=W.git_status(self.child_ws)["branch"],
                        expectedHead=W.git_status(self.child_ws)["head"],
                    ),
                    self.sv,
                )
            self.assertEqual(error.exception.code, "writer_busy")
        finally:
            W.stop_process(process["id"])
            until = time.monotonic() + 5
            while (
                W.process_record(process["id"])["state"]
                in {"running", "starting", "stopping"}
                and time.monotonic() < until
            ):
                time.sleep(0.05)
        from unittest.mock import patch

        real_git = W.safe_git

        def external_writer(ws, args, **kwargs):
            if args[:2] in (["worktree", "move"], ["worktree", "remove"]):
                (self.child / ".env").write_text("NEW_IGNORED_CONTENT", encoding="utf8")
            return real_git(ws, args, **kwargs)

        with patch.object(W, "safe_git", side_effect=external_writer):
            result = I.recycle(
                self.parent["id"],
                self.task,
                dict(
                    confirm=True,
                    expectedRevision=revision,
                    expectedBranch=W.git_status(self.child_ws)["branch"],
                    expectedHead=W.git_status(self.child_ws)["head"],
                ),
                self.sv,
            )
        self.assertEqual(result["cleanup"]["state"], "recycled")
        self.assertFalse(self.child.exists())
        self.assertTrue(Path(result["cleanup"]["retainedPath"]).is_dir())
        self.assertEqual(
            (Path(result["cleanup"]["retainedPath"]) / ".env").read_text(),
            "NEW_IGNORED_CONTENT",
        )
        self.addCleanup(
            lambda: W.safe_git(
                self.ws,
                ["worktree", "remove", "--force", result["cleanup"]["retainedPath"]],
                check=False,
            )
        )
        with zipfile.ZipFile(result["cleanup"]["archive"]) as archive:
            self.assertEqual(archive.read("new.txt"), b"preserve this output")
