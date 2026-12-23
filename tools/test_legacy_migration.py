"""Migration keeps originals and grants nothing; human tools share writer ownership."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch
from tools.test_conversations import ConversationFixture
from loop import workbench as W


class MigrationTests(ConversationFixture, unittest.TestCase):
    def test_plan_content_tampering_and_incomplete_backup_cannot_replay(self):
        from loop import legacy_migration as M

        self.legacy()
        plan = self.request("POST", body=dict(operation="preview"))[1]
        changed = dict(plan)
        changed["candidates"] = []
        W.atomic_json(M.plan_path(plan["id"]), changed)
        body = dict(
            operation="apply",
            planId=plan["id"],
            planHash=plan["planHash"],
            confirm=True,
        )
        self.assertEqual(self.request("POST", body=body)[0], 409)
        W.atomic_json(M.plan_path(plan["id"]), plan)
        original = M.atomic_json

        def fail_manifest(path, value):
            if Path(path).name == "manifest.json":
                raise OSError("fixture backup manifest interrupted")
            return original(path, value)

        before = W.registry()
        with patch.object(M, "atomic_json", side_effect=fail_manifest):
            status, result = self.request("POST", body=body)
        self.assertEqual(status, 202)
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(before, W.registry())
        body["operation"] = "reconcile"
        status, result = self.request("POST", body=body)
        self.assertEqual((status, result["state"]), (200, "not_applied"))
        self.assertEqual(before, W.registry())
        self.assertTrue((W.home() / "migration-backups" / plan["id"]).exists())

    def test_large_legacy_rows_use_bounded_pages_and_original_byte_cursors(self):
        from loop import legacy_migration as M, event_index as EI

        _, directory = self.legacy()
        path = directory / "events.jsonl"
        path.write_text(
            "".join(
                json.dumps(dict(seq=i, act="say", text="x" * 300000)) + "\n"
                for i in range(1, 31)
            ),
            encoding="utf8",
        )
        EI.rows(path, limit=1)  # existing derived index may already cover all rows
        plan = self.request("POST", body=dict(operation="preview"))[1]
        self.request(
            "POST",
            body=dict(
                operation="apply",
                planId=plan["id"],
                planHash=plan["planHash"],
                confirm=True,
            ),
        )
        code, page = W.handle(
            "GET", "/api/v2/migration/history/old-session", {}, {}, self.sv
        )
        self.assertEqual(code, 200)
        self.assertLess(len(json.dumps(page).encode()), 3 * 1024 * 1024)
        self.assertTrue(page["hasMore"])
        self.assertTrue(page["pageClipped"])
        _, older = W.handle(
            "GET",
            "/api/v2/migration/history/old-session",
            dict(
                before_offset=[str(page["beforeOffset"])],
                generation=[page["generation"]],
            ),
            {},
            self.sv,
        )
        self.assertLess(older["events"][-1]["seq"], page["events"][0]["seq"])

    def test_interrupted_metadata_write_reconciles_without_reimport(self):
        from loop import legacy_migration as M

        self.legacy()
        plan = self.request("POST", body=dict(operation="preview"))[1]
        original = M.atomic_json

        def fail_format(path, value):
            if Path(path) == M.format_path():
                raise OSError("fixture crash before format marker")
            return original(path, value)

        body = dict(
            operation="apply",
            planId=plan["id"],
            planHash=plan["planHash"],
            confirm=True,
        )
        with patch.object(M, "atomic_json", side_effect=fail_format):
            status, result = self.request("POST", body=body)
        self.assertEqual(status, 202)
        self.assertEqual(result["state"], "unknown")
        before = W.registry()
        body["operation"] = "reconcile"
        self.assertEqual(self.request("POST", body=body)[1]["state"], "applied")
        self.assertEqual(before, W.registry())

    def test_stale_preview_and_future_data_are_not_overwritten(self):
        from loop import legacy_migration as M

        _, directory = self.legacy()
        plan = self.request("POST", body=dict(operation="preview"))[1]
        path = directory / "session.json"
        path.write_text(
            json.dumps(dict(cwd=str(self.root), changed=True)), encoding="utf8"
        )
        body = dict(
            operation="apply",
            planId=plan["id"],
            planHash=plan["planHash"],
            confirm=True,
        )
        self.assertEqual(self.request("POST", body=body)[0], 409)
        W.atomic_json(M.format_path(), dict(schemaVersion=99, minWriter=99))
        self.assertEqual(self.request("POST", body=dict(operation="preview"))[0], 409)
        self.assertEqual(json.loads(M.format_path().read_text())["schemaVersion"], 99)
        with self.assertRaises(W.Problem):
            M.check_client("/api/policy", "1")

    def test_human_edit_is_audited_and_cannot_bypass_active_agent_writer(self):
        import os

        ws, _ = self.legacy()
        file = Path(ws["path"]) / "a.txt"
        file.write_text("before", encoding="utf8")
        path = "/api/v2/workspaces/" + ws["id"] + "/file"
        old = W.file_read(ws, "a.txt")
        code, result = W.handle(
            "POST",
            path,
            {},
            dict(path="a.txt", text="after", expectedRevision=old["revision"]),
            self.sv,
        )
        self.assertEqual(code, 200)
        self.assertTrue(result["humanActionId"])
        ledger = W.handle("GET", "/api/v2/human-actions", {}, {}, self.sv)[1]
        edit = next(r for r in ledger["items"] if r["id"] == result["humanActionId"])
        self.assertEqual(edit["actor"], "human")
        self.assertEqual(edit["effect"]["revision"], W.digest(b"after"))
        self.assertNotIn("text", edit)
        _, thread = self.call("POST")
        directory = self.root / thread["id"]
        W.RT.register(directory, os.getpid())
        W.change_registry(
            lambda r: r["threads"][thread["id"]].update(
                resourceSnapshot=dict(
                    resources=[
                        dict(id="code", kind="code", path=ws["path"], write=True)
                    ]
                )
            )
        )
        code, _ = W.handle(
            "POST",
            path,
            {},
            dict(
                path="a.txt",
                text="should not write",
                expectedRevision=result["revision"],
            ),
            self.sv,
        )
        self.assertEqual(code, 409)
        self.assertEqual(file.read_text(), "after")

    def request(self, method, suffix="", body=None):
        return W.handle(method, "/api/v2/migration" + suffix, {}, body or {}, self.sv)

    def legacy(self):
        project = self.root / "project"
        project.mkdir()
        ws = W.register(str(project))
        directory = self.root / "runs" / "old-session"
        directory.mkdir(parents=True)
        (directory / "session.json").write_text(
            json.dumps(dict(cwd=str(project), title="old")), encoding="utf8"
        )
        (directory / "events.jsonl").write_text(
            json.dumps(dict(seq=1, act="say", text="original")) + "\n", encoding="utf8"
        )
        orphan = self.root / "runs" / "no-cwd"
        orphan.mkdir()
        (orphan / "session.json").write_text(
            json.dumps(dict(title="unknown")), encoding="utf8"
        )
        return ws, directory

    def test_preview_backup_apply_is_idempotent_and_does_not_grant_resources(self):
        ws, directory = self.legacy()
        old = (directory / "session.json").read_bytes()
        status, plan = self.request("POST", body=dict(operation="preview"))
        self.assertEqual(status, 200)
        self.assertEqual(plan["state"], "prepared")
        match = next(r for r in plan["candidates"] if r["id"] == "old-session")
        unknown = next(r for r in plan["candidates"] if r["id"] == "no-cwd")
        self.assertEqual(match["workspaceId"], ws["id"])
        self.assertIsNone(unknown["workspaceId"])
        body = dict(
            operation="apply",
            planId=plan["id"],
            planHash=plan["planHash"],
            confirm=True,
        )
        status, result = self.request("POST", body=body)
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "applied")
        self.assertTrue(Path(result["backup"]).is_dir())
        self.assertEqual(old, (directory / "session.json").read_bytes())
        registry = W.registry()
        self.assertEqual(
            registry["legacyHistory"]["old-session"]["workspaceId"], ws["id"]
        )
        self.assertNotIn("old-session", registry["threads"])
        self.assertFalse(registry.get("projects"))
        self.assertEqual(self.request("POST", body=body)[1]["state"], "applied")
