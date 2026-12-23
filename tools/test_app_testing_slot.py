"""Application ownership and run isolation that a single desktop happy path cannot cover."""

import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from loop import app_hosted_extensions as apps, app_formatting as formatting, app_testing as testing, plugins, workbench as W


def original(*, version="1.0", name="test-provider"):
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr("extension.vsixmanifest", "<PackageManifest/>")
        archive.writestr(
            "extension/package.json",
            json.dumps(
                dict(
                    publisher="sample",
                    name=name,
                    categories=["Testing"],
                    version=version,
                    engines=dict(vscode="*"),
                    main="./main.js",
                )
            ),
        )
        archive.writestr("extension/main.js", "// A manifest-only install fixture")
    return buffer.getvalue()


class ApplicationSlots(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.object(W, "home", return_value=Path(self.temp.name)))
        self.raw = original()
        self.body = dict(
            slot=testing.SLOT, archive=base64.b64encode(self.raw).decode(), sha256=W.digest(self.raw)
        )

    def install(self, parent):
        return apps.route([parent, "children"], "POST", self.body)[1]

    def test_same_original_belongs_to_two_separate_applications(self):
        self.enterContext(patch.dict(apps.APPLICATION_SLOTS, {"another-app": {testing.SLOT: testing}}))
        first, second = self.install("code-workroom"), self.install("another-app")
        self.assertNotEqual(first["packageId"], second["packageId"])
        self.assertEqual(first, self.install("code-workroom"))
        self.assertEqual(plugins.capture(), [])
        enabled = plugins.change(
            first["packageId"],
            dict(expectedRevision=first["revision"], confirm=True, remoteEnabled=True, writeEnabled=True),
        )
        self.assertEqual([p["id"] for p in plugins.capture()], [first["packageId"]])
        plugins.change(first["packageId"], dict(expectedRevision=enabled["revision"], remove=True))
        self.assertEqual(apps.route(["code-workroom", "children"], "GET", {})[1]["children"], [])
        self.assertEqual(apps.route(["another-app", "children"], "GET", {})[1]["children"], [second])

    def test_unregistered_slot_or_changed_archive_cannot_create_an_install(self):
        with self.assertRaises(W.Problem):
            self.install("another-app")
        with self.assertRaises(W.Problem):
            apps.route(["code-workroom", "children"], "POST", dict(self.body, slot="not-a-slot"))
        with self.assertRaises(W.Problem):
            apps.route(["code-workroom", "children"], "POST", dict(self.body, sha256="0" * 64))
        self.assertFalse(plugins.state()["plugins"])

    def test_catalog_declares_supported_slots_for_a_checked_checkout(self):
        root = Path(self.temp.name).resolve()
        view = dict(
            project={"id": "project"}, status="ready", scopeRevision="scope-a",
            roots=[dict(resourceId="worktree", path=str(root), checkout="worktree")],
        )
        query = dict(conversationId=["thread"], resourceId=["worktree"])
        with patch("loop.project_workroom.context", return_value=view) as scope:
            _, listing = apps.route(["code-workroom", "children"], "GET", {}, query=query)
            scope.assert_called_once_with("thread", None)
            self.assertEqual(listing["scope"]["checkout"], "worktree")
            self.assertEqual(listing["scope"]["scopeRevision"], "scope-a")
            self.assertEqual(listing["slots"][testing.SLOT]["category"], "Testing")
            self.assertEqual(listing["slots"][formatting.SLOT]["category"], "Formatters")
            with self.assertRaises(W.Problem) as wrong:
                apps.route(["code-workroom", "children"], "GET", {}, query=dict(query, resourceId=["foreign"]))
            self.assertEqual(wrong.exception.code, "resource_denied")

    def test_explicit_replace_is_atomic_idempotent_and_keeps_the_other_parent(self):
        self.enterContext(patch.dict(apps.APPLICATION_SLOTS, {"another-app": {testing.SLOT: testing}}))
        first, neighbor = self.install("code-workroom"), self.install("another-app")
        old = plugins.change(
            first["packageId"],
            dict(expectedRevision=first["revision"], confirm=True, remoteEnabled=True, writeEnabled=True),
        )
        after = original(version="2.0")
        body = dict(self.body, archive=base64.b64encode(after).decode(), sha256=W.digest(after),
                    expectedRevision=old["revision"], requestId="replace-fixture-0001")
        route = ["code-workroom", "children", first["packageId"], "replace"]
        with self.assertRaises(W.Problem) as stale:
            apps.route(route, "POST", dict(body, expectedRevision=first["revision"]))
        self.assertEqual(stale.exception.code, "plugin_changed")
        with patch.object(plugins, "save", side_effect=OSError("test store unavailable")):
            with self.assertRaises(W.Problem) as failed:
                apps.route(route, "POST", body)
            self.assertEqual(failed.exception.code, "plugin_store_unavailable")
        self.assertTrue(plugins.state()["plugins"][first["packageId"]]["remoteEnabled"])
        code, receipt = apps.route(route, "POST", body)
        self.assertEqual(code, 200)
        self.assertEqual(apps.route(route, "POST", body)[1], receipt)
        with self.assertRaises(W.Problem) as duplicate:
            apps.route(route, "POST", dict(body, sha256="0" * 64))
        self.assertEqual(duplicate.exception.code, "plugin_request_conflict")
        self.assertEqual(receipt["previous"]["id"], first["packageId"])
        self.assertNotEqual(receipt["installed"]["id"], first["packageId"])
        current = apps.route(["code-workroom", "children"], "GET", {})[1]["children"][0]
        self.assertEqual(current["version"], "2.0")
        self.assertFalse(current["enabled"])
        self.assertTrue(plugins.state()["plugins"][first["packageId"]]["removed"])
        self.assertEqual(apps.route(["another-app", "children"], "GET", {})[1]["children"], [neighbor])

    def test_replacement_requires_same_application_slot_and_extension(self):
        self.enterContext(patch.dict(apps.APPLICATION_SLOTS, {"another-app": {testing.SLOT: testing}}))
        first = self.install("code-workroom")
        route = ["code-workroom", "children", first["packageId"], "replace"]
        identity = dict(expectedRevision=first["revision"], requestId="replace-fixture-0001")
        for endpoint, slot in ((["another-app", *route[1:]], testing.SLOT), (route, formatting.SLOT)):
            with self.assertRaises(W.Problem) as wrong_slot:
                apps.route(endpoint, "POST", dict(self.body, slot=slot, **identity))
            self.assertEqual(wrong_slot.exception.code, "app_slot")
        changed = original(version="2.0", name="unrelated")
        with self.assertRaises(W.Problem) as wrong:
            apps.route(route, "POST", dict(
                self.body, archive=base64.b64encode(changed).decode(), sha256=W.digest(changed),
                expectedRevision=first["revision"], requestId="replace-fixture-0001",
            ))
        self.assertEqual(wrong.exception.code, "app_extension_changed")
        self.assertEqual(apps.route(["code-workroom", "children"], "GET", {})[1]["children"], [first])

    def test_replacement_replays_a_completed_segmented_upload(self):
        first = self.install("code-workroom")
        raw = original(version="2.0")
        sha = W.digest(raw)
        route = ["code-workroom", "uploads"]
        _, start = apps.route(route, "POST", dict(slot=testing.SLOT, size=len(raw), sha256=sha))
        token = start["upload"]
        apps.route(route, "POST", dict(
            slot=testing.SLOT, upload=token, index=0, chunk=base64.b64encode(raw).decode(),
        ))
        body = dict(slot=testing.SLOT, upload=token, sha256=sha,
                    expectedRevision=first["revision"], requestId="replace-fixture-upload")
        replacement = ["code-workroom", "children", first["packageId"], "replace"]
        _, receipt = apps.route(replacement, "POST", body)
        self.assertEqual(apps.route(replacement, "POST", body)[1], receipt)

    def test_selecting_a_file_requires_the_current_execute_grant(self):
        with patch.object(
            testing, "checkout", side_effect=W.Problem("resource_denied", "not granted", 403)
        ) as grant:
            with self.assertRaises(W.Problem):
                testing.selected_file("thread", dict(resource_id="resource", test_file="suite.test.mjs"))
            grant.assert_called_once_with("thread", "resource", "execute")

    def test_other_run_or_child_cannot_read_an_operation(self):
        job = dict(owner="thread", packageId="child", revision=1, agentRun="run-a")
        client = testing.Client("thread", {"id": "child", "revision": 1}, lambda: None)
        params = dict(name="read_test_run", arguments=dict(run_id="saved-operation"))
        with (
            patch.dict(testing._jobs, {"saved-operation": job}),
            patch("loop.tools.current_call", return_value={"runId": "run-b"}),
        ):
            with self.assertRaises(W.Problem) as error:
                client.request("tools/call", params)
            self.assertEqual(error.exception.code, "app_run_denied")
        client = testing.Client("thread", {"id": "another-child", "revision": 1}, lambda: None)
        with (
            patch.dict(testing._jobs, {"saved-operation": job}),
            patch("loop.tools.current_call", return_value={"runId": "run-a"}),
        ):
            with self.assertRaises(W.Problem) as error:
                client.request("tools/call", params)
            self.assertEqual(error.exception.code, "app_run_denied")


if __name__ == "__main__":
    unittest.main()
