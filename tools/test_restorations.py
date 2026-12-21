import base64
import os
from pathlib import Path
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as A
from loop import workbench as W, code_service as C, restorations as R, evidence


class RestorationTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant
    run_tool = A.AgentCodeTests.run_tool

    def test_git_symlink_entries_are_refused_even_with_windows_plainfile_representation(
        self,
    ):
        root = self.prepare_write()
        blob = (
            W.safe_git(self.ws, ["hash-object", "-w", "--stdin"], input=b"target.py")
            .stdout.decode()
            .strip()
        )
        W.safe_git(
            self.ws,
            ["update-index", "--add", "--cacheinfo", "120000," + blob + ",calc.py"],
        )
        code, result = self.call("POST", self.url, {"operationId": self.source["id"]})
        self.assertEqual(code, 409, result)
        self.assertEqual(result["code"], "linked_file")
        self.assertEqual((root / "calc.py").read_bytes(), self.fixed)

    @unittest.skipUnless(os.name == "nt", "Windows NTFS junction test")
    def test_junction_components_and_final_handle_path_cannot_redirect_restoration(
        self,
    ):
        import subprocess

        root = self.prepare_write()
        target = root / "target-dir"
        target.mkdir()
        file = target / "item.py"
        file.write_bytes(b"original")
        alias = root / "alias"
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(target)], capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with self.assertRaises(W.Problem):
            R.checked_path(self.ws, "alias/item.py")
        with self.assertRaises(W.Problem):
            W.save_bytes(self.ws, "alias/item.py", b"restored", W.digest(b"original"))
        self.assertEqual(file.read_bytes(), b"original")

    def test_write_only_agent_cannot_modify_internal_authorization_when_data_is_in_repo(
        self,
    ):
        from loop import projects, loop as L
        from loop.provider import MockProvider
        from loop.tools import Registry, Tool

        root = self.prepare_write()
        self.grant(permission="read", confirm=True, write=True, execute=False)
        projects.snapshot(self.t["id"])
        (root / ".gitignore").write_text("runs/\n")
        registry = W.registry()
        with patch.object(W.P, "data_root", return_value=root):
            W.atomic_json(W.home() / "registry.json", registry)
            target = W.home() / "restoration-plans" / ("a" * 32 + ".json")
            W.atomic_json(target, {"state": "draft", "expiresAt": 0})
            before = target.read_bytes()
            relative = target.relative_to(root).as_posix()
            reg = Registry().add(
                Tool(
                    "write_project_file",
                    "bounded code write",
                    {},
                    C.adapter(self.execution_root, "write"),
                    zone="offflow",
                    kind="write",
                )
            )
            operations_before = C.operations(self.t["id"])

            def attempt_write(task, **args):
                result = L.run(
                    task,
                    MockProvider([
                        {"tool": "write_project_file", "args": dict(resource_id=self.r["id"], **args)},
                        {"text": "done"},
                    ]),
                    reg,
                    lambda _: {"ok": True},
                    session=self.session,
                    max_turns=2,
                )
                denied, = [
                    action for action in result["actions"]
                    if action["act"] == "action" and action.get("tool") == "write_project_file"
                    and action.get("state") == "failed"
                ]
                self.assertEqual(denied["impact"]["code"], "resource_denied", denied)
                self.assertEqual(C.operations(self.t["id"]), operations_before)

            attempt_write(
                "attempt self approval",
                relative_path=relative,
                text='{"state":"authorized","expiresAt":99999999999}',
                expected_revision=W.digest(before),
            )
            self.assertEqual(target.read_bytes(), before)
            with self.assertRaises(W.Problem):
                projects.read_resource(self.t["id"], self.r["id"], relative)
            from loop import baseline

            self.assertIsNotNone(baseline.hit("write", target))
            self.assertIsNotNone(baseline.hit("read", target))
            with patch.object(W.P, "app_root", return_value=root):
                with self.assertRaises(W.Problem):
                    W.agent_file_path(self.ws, "loop/restorations.py", write=True)
                attempt_write(
                    "attempt module shadowing",
                    relative_path="base64.py",
                    text='raise RuntimeError("must not load")',
                    create=True,
                )
                self.assertFalse((root / "base64.py").exists())
                self.assertIsNotNone(baseline.hit("write", root / "sitecustomize.py"))

    def test_mixed_line_endings_and_bom_are_restored_as_exact_backup_bytes(self):
        import codecs

        raw = codecs.BOM_UTF8 + b"def add(a,b):\r\n    return a-b\n"
        root = self.prepare_write(baseline=raw)
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        self.assertEqual(self.restore(plan)["state"], "completed")
        self.assertEqual((root / "calc.py").read_bytes(), raw)

    def test_original_lf_restores_even_when_current_file_has_crlf(self):
        root = self.prepare_write(write_text="def add(a,b):\r\n    return a+b\r\n")
        self.assertIn(b"\r\n", (root / "calc.py").read_bytes())
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        self.assertEqual(self.restore(plan)["state"], "completed")
        self.assertEqual((root / "calc.py").read_bytes(), self.original)

    @unittest.skipUnless(os.name == "nt", "Windows share-zero CreateFileW handle lock test")
    def test_exclusive_restore_denies_a_real_competing_writer(self):
        import subprocess, sys
        from loop import exclusive_file

        root = self.prepare_write()
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        original = exclusive_file._open_stream
        writers = []

        def check(handle, kernel):
            stream = original(handle, kernel)
            script = (
                "from pathlib import Path\nPath("
                + repr(str(root / "calc.py"))
                + ").write_bytes(b'concurrent human edit')\n"
            )
            result = subprocess.run([sys.executable, "-c", script], capture_output=True)
            writers.append(result)
            return stream

        with patch.object(exclusive_file, "_open_stream", side_effect=check):
            operation = self.restore(plan)
        self.assertEqual(operation["state"], "completed", operation)
        self.assertTrue(writers)
        self.assertTrue(
            all(r.returncode != 0 and b"PermissionError" in r.stderr for r in writers)
        )
        self.assertEqual((root / "calc.py").read_bytes(), self.original)

    def test_branch_switch_with_identical_content_still_invalidates_authorization(self):
        root = self.prepare_write()
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        W.safe_git(self.ws, ["switch", "-c", "agent/other-branch"])
        self.assertEqual(self.restore(plan)["state"], "failed")
        self.assertEqual((root / "calc.py").read_bytes(), self.fixed)

    def prepare_write(
        self, relative="calc.py", create=False, baseline=None, write_text=None
    ):
        root = self.setup_code()
        W.safe_git(self.ws, ["checkout", "-b", "agent/restore"])
        if baseline is not None:
            (root / "calc.py").write_bytes(baseline)
        self.original = (root / "calc.py").read_bytes()
        if relative != "calc.py" and not create:
            (root / relative).write_text("old untracked")
        args = dict(
            resource_id=self.r["id"],
            relative_path=relative,
            text=write_text
            if write_text is not None
            else "def add(a,b):\n    return a+b\n",
        )
        if create:
            args["create"] = True
        else:
            args["expected_revision"] = W.file_read(self.ws, relative)["revision"]
        self.run_tool("write_project_file", args)
        self.source = C.operations(self.t["id"])["operations"][-1]
        self.fixed = (root / relative).read_bytes()
        self.url = "/" + self.t["id"] + "/restorations"
        return root

    def prepare_plan(self):
        code, plan = self.call("POST", self.url, {"operationId": self.source["id"]})
        self.assertEqual(code, 200, plan)
        return plan

    def approve(self, plan, **extra):
        return self.call(
            "POST",
            self.url + "/" + plan["id"] + "/approve",
            dict(confirm=True, expectedPlanRevision=plan["planRevision"], **extra),
        )

    def restore(self, plan):
        self.run_tool(
            "restore_project_file", {"resource_id": self.r["id"], "plan_id": plan["id"]}
        )
        return C.operations(self.t["id"])["operations"][-1]

    def test_restore_requires_human_approval_preserves_replaced_file_and_records_new_action(
        self,
    ):
        root = self.prepare_write()
        plan = self.prepare_plan()
        refused = self.restore(plan)
        self.assertEqual(refused["state"], "failed")
        self.assertEqual((root / "calc.py").read_bytes(), self.fixed)
        self.assertEqual(self.approve(plan)[0], 200)
        restored = self.restore(plan)
        self.assertEqual(restored["state"], "completed", restored)
        self.assertEqual((root / "calc.py").read_bytes(), self.original)
        backup = W.read(W.home() / "code-backups" / (restored["id"] + ".json"))
        self.assertEqual(base64.b64decode(backup["original"]), self.fixed)
        fact = evidence.detail(self.t["id"], restored["source"]["actionId"], self.sv)
        self.assertEqual(fact["state"], "completed")
        self.assertEqual(fact["impact"]["restoresOperationId"], self.source["id"])
        count = len(list((W.home() / "code-backups").glob("*.json")))
        replay = self.restore(plan)
        self.assertTrue(replay["result"]["idempotentReplay"])
        self.assertEqual(len(list((W.home() / "code-backups").glob("*.json"))), count)

    def test_external_edit_and_project_change_are_not_overwritten(self):
        root = self.prepare_write()
        plan = self.prepare_plan()
        (root / "another.txt").write_text("other resource change")
        self.assertEqual(self.approve(plan)[0], 409)
        advanced = self.prepare_plan()
        self.assertTrue(advanced["projectAdvanced"])
        self.assertEqual(self.approve(advanced)[0], 409)
        self.assertEqual(self.approve(advanced, acknowledgeProjectAdvance=True)[0], 200)
        (root / "calc.py").write_text("human later edit")
        self.assertEqual(self.restore(advanced)["state"], "failed")
        self.assertEqual((root / "calc.py").read_text(), "human later edit")
        self.assertTrue((root / "another.txt").exists())

    def test_untracked_new_files_and_incomplete_backup_are_not_automatically_restored(
        self,
    ):
        self.prepare_write(relative="untracked.txt")
        self.assertEqual(
            self.call("POST", self.url, {"operationId": self.source["id"]})[0], 409
        )
        backup = W.home() / "code-backups" / (self.source["id"] + ".json")
        backup.write_text("{")
        self.assertEqual(
            self.call("POST", self.url, {"operationId": self.source["id"]})[0], 409
        )

    def test_write_failure_after_commit_remains_unknown_and_is_not_replayed(self):
        root = self.prepare_write()
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        original = W.save_bytes

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("lost write acknowledgement")

        with patch.object(W, "save_bytes", side_effect=lost):
            operation = self.restore(plan)
        self.assertEqual(operation["state"], "unknown", operation)
        self.assertEqual(R.load(self.t["id"], plan["id"])["state"], "unknown")
        self.assertEqual((root / "calc.py").read_bytes(), self.original)
        fact = evidence.detail(self.t["id"], operation["source"]["actionId"], self.sv)
        self.assertEqual(fact["state"], "unknown")
        self.assertEqual(self.restore(plan)["state"], "unknown")
        self.assertEqual((root / "calc.py").read_bytes(), self.original)

    def test_revoked_write_and_expired_plan_cannot_execute(self):
        root = self.prepare_write()
        plan = self.prepare_plan()
        self.assertEqual(self.approve(plan)[0], 200)
        self.grant(permission="read", confirm=True, write=False, execute=False)
        self.run_tool(
            "restore_project_file", {"resource_id": self.r["id"], "plan_id": plan["id"]}
        )
        self.assertEqual((root / "calc.py").read_bytes(), self.fixed)
        self.grant(permission="read", confirm=True, write=True)
        with patch.object(R.time, "time", return_value=plan["created"] + 10000):
            self.restore(plan)
        self.assertEqual((root / "calc.py").read_bytes(), self.fixed)
