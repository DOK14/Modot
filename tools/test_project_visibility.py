"""Project visibility keeps the original registration, checkout and chat records."""
import json
import unittest
from unittest.mock import patch

from loop import projects, workbench as W
from tools.test_conversations import ConversationFixture


class ProjectVisibilityTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.checkout = self.root / "existing-project"
        self.checkout.mkdir()
        self.source = self.checkout / "keep.txt"
        self.source.write_text("kept", encoding="utf8")
        _, self.owner = W.handle(
            "POST", "/api/v2/projects", {}, dict(path=str(self.checkout), confirm=True), self.sv,
        )
        _, self.thread = self.call("POST", body=dict(projectId=self.owner["id"], title="Original chat"))
        self.events = self.sv._resolve_sid(self.thread["id"]) / "events.jsonl"
        self.events.write_text(json.dumps({"act": "say", "text": "retained"}) + "\n", encoding="utf8")

    def change(self, removed, revision=1, **fields):
        return W.handle(
            "POST", "/api/v2/projects/" + self.owner["id"] + "/visibility", {},
            dict(removed=removed, expectedRevision=revision, **fields), self.sv,
        )

    def listing(self):
        return W.handle("GET", "/api/v2/projects", {}, {}, self.sv)[1]

    def test_remove_and_restore_keep_project_identity_and_chat(self):
        self.assertEqual(self.change(True)[1]["code"], "confirmation")
        before = self.events.read_bytes()
        status, hidden = self.change(True, confirm=True)
        self.assertEqual(status, 200)
        self.assertEqual(hidden["visibilityRevision"], 2)
        self.assertEqual(self.listing()["projects"], [])
        self.assertEqual([p["id"] for p in self.listing()["removedProjects"]], [self.owner["id"]])
        self.assertEqual(projects.conversation(self.thread["id"])["projectId"], self.owner["id"])
        self.assertEqual(self.events.read_bytes(), before)
        self.assertEqual(self.source.read_text(encoding="utf8"), "kept")
        self.assertEqual(
            self.call("POST", body={"projectId": self.owner["id"]})[1]["code"], "project_removed",
        )
        self.assertEqual(self.change(False)[1]["code"], "project_visibility_changed")
        _, restored = self.change(False, 2)
        self.assertEqual(restored["id"], self.owner["id"])
        self.assertEqual(restored["resources"], self.owner["resources"])
        self.assertEqual(self.listing(), {"projects": [restored]})

    def test_active_chats_and_waiting_approvals_cannot_be_hidden(self):
        for runtime in ({"active": True, "state": "running"}, {"active": False, "state": "waiting_approval"}):
            with self.subTest(runtime=runtime), patch.object(W.RT, "status", return_value=runtime):
                status, response = self.change(True, confirm=True)
                self.assertEqual((status, response["code"]), (409, "project_active"))
                self.assertEqual(self.listing(), {"projects": [self.owner]})

    def test_reopening_same_folder_restores_its_original_project(self):
        self.assertEqual(self.change(True, confirm=True)[0], 200)
        status, restored = W.handle(
            "POST", "/api/v2/projects", {}, dict(path=str(self.checkout), confirm=True), self.sv,
        )
        self.assertEqual(status, 200)
        self.assertEqual(restored["id"], self.owner["id"])
        self.assertFalse(restored["removed"])
        self.assertEqual(restored["visibilityRevision"], 3)
        self.assertEqual(self.listing(), {"projects": [restored]})
