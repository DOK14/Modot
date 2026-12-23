"""Exercise the installed data page contract through the same routes as the desktop."""
import json
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from loop import plugin_data_pages, plugins, workbench as W
from tools.test_conversations import ConversationFixture


SAMPLES = Path(__file__).resolve().parents[1] / "examples" / "plugin-catalog"
PAGE = "overview"


class PluginDataPages(ConversationFixture, unittest.TestCase):
    def plugin(self, method, path="", *, query=None, body=None, status=200):
        code, result = W.handle(method, "/api/v2/plugins" + path, query or {}, body or {}, self.sv)
        self.assertEqual(code, status, result)
        return result

    def install(self, path):
        preview = self.plugin("POST", "/preview", body={"path": str(path)})
        return self.plugin("POST", "/install", body={"path": str(path), "fingerprint": preview["fingerprint"]})

    def binding(self, package, revision=0):
        return dict(fingerprint=package["fingerprint"], revision=package["revision"], pageRevision=revision)

    def page(self, package, method, revision=0, *, tail="", body=None, status=200):
        values = self.binding(package, revision)
        route = f"/contributions/{package['id']}/pages/{PAGE}{tail}"
        if method == "GET":
            return self.plugin(method, route, query={key: [str(value)] for key, value in values.items()}, status=status)
        return self.plugin(method, route, body={**values, **(body or {})}, status=status)

    def switch(self, package, revision, enabled, status=200):
        return self.page(package, "POST", revision, body={"enabled": enabled}, status=status)

    def draft(self, package, revision, owner, status=200, **extra):
        return self.page(package, "POST", revision, tail="/draft",
                         body=dict(conversationId=owner, exampleIndex=0, **extra), status=status)

    def variant(self, folder, **fields):
        source = Path(shutil.copytree(SAMPLES / "studio-v1", self.root / folder))
        descriptor = source / "data-pages" / "overview.json"
        value = json.loads(descriptor.read_text(encoding="utf-8"))
        value.update(fields)
        descriptor.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return source

    def thread(self):
        code, thread = self.call("POST", body={"title": "草稿宿主测试"})
        self.assertEqual(code, 200, thread)
        return thread["id"]

    def test_explicit_enable_independent_page_revision_and_draft_authority(self):
        package = self.install(SAMPLES / "studio-v1")
        row = package["contributions"][0]
        self.assertEqual((row["status"], row["pageRevision"]), ("disabled", 0))
        before = self.plugin("GET", "/contributions")["snapshot"]
        self.assertEqual(self.page(package, "GET", status=403)["code"], "plugin_page_disabled")
        enabled = self.switch(package, 0, True)
        self.assertEqual((enabled["revision"], enabled["pageRevision"]), (package["revision"], 1))
        self.assertNotEqual(before, self.plugin("GET", "/contributions")["snapshot"])
        page = self.page(package, "GET", 1)["page"]
        self.assertEqual(page["title"], "审阅记录")
        owner = self.thread()
        approval = self.draft(package, 1, owner)
        self.assertEqual((approval["conversationId"], approval["text"]), (owner, page["examples"][0]["text"]))
        self.assertEqual(self.draft(package, 1, owner, status=400, text="injected")["code"], "plugin_page_arguments")
        self.assertEqual(self.draft(package, 1, "missing", status=404)["code"], "not_found")
        self.call("POST", f"/{owner}/archive", {"archived": True})
        self.assertEqual(self.draft(package, 1, owner, status=403)["code"], "plugin_page_draft_unavailable")

        mcp = self.plugin("POST", "/" + package["id"], body=dict(expectedRevision=package["revision"], remoteEnabled=True, confirm=True))
        mcp = self.plugin("POST", "/" + package["id"], body=dict(expectedRevision=mcp["revision"], remoteEnabled=False))
        self.assertEqual(self.page(mcp, "GET", 1)["page"], page)
        self.assertEqual(self.page(package, "GET", 1, status=409)["code"], "plugin_changed")

    def test_same_name_readonly_invalid_and_legacy_pages(self):
        primary, neighbor = self.install(SAMPLES / "studio-v1"), self.install(self.variant("readonly", title="另一份展板", actions=[]))
        self.assertEqual(primary["name"], neighbor["name"])
        self.assertNotEqual(primary["id"], neighbor["id"])
        self.switch(primary, 0, True)
        self.switch(neighbor, 0, True)
        self.assertEqual(self.page(primary, "GET", 1)["page"]["title"], "审阅记录")
        self.assertEqual(self.page(neighbor, "GET", 1)["page"]["title"], "另一份展板")
        self.assertEqual(self.draft(neighbor, 1, self.thread(), status=403)["code"], "plugin_page_action_denied")

        for i, fields in enumerate((dict(version=2), dict(actions=["send"]), dict(packageKey="wrong.example"),
                                    dict(conversationId="fixed"), dict(examples=[dict(title="x",text="x",url="file://x")]))):
            broken = self.install(self.variant(f"broken-{i}", **fields))
            self.assertEqual(self.switch(broken, 0, True, status=422)["code"], "plugin_page_invalid")
            self.assertEqual(self.page(broken, "GET", 0, status=403)["code"], "plugin_page_disabled")
        legacy = self.install(SAMPLES / "namesake")
        self.assertEqual(legacy["contributions"][0]["status"], "declared-only")
        self.assertEqual(self.switch(legacy, 0, True, status=404)["code"], "plugin_page_missing")

    def test_revocation_between_descriptor_and_reply_and_reinstall(self):
        package = self.install(SAMPLES / "studio-v1")
        self.switch(package, 0, True)
        load = plugin_data_pages._descriptor

        def disable_after_read(current, page_id):
            descriptor = load(current, page_id)
            self.switch(package, 1, False)
            return descriptor

        with patch.object(plugin_data_pages, "_descriptor", side_effect=disable_after_read):
            self.assertEqual(self.draft(package, 1, self.thread(), status=403)["code"], "plugin_page_disabled")
        self.switch(package, 2, True)
        self.assertEqual(self.page(package, "GET", 1, status=409)["code"], "plugin_page_changed")
        self.assertEqual(self.page(package, "GET", 3)["pageRevision"], 3)

        self.plugin("POST", "/" + package["id"], body=dict(expectedRevision=package["revision"], remove=True))
        self.assertEqual(self.page(package, "GET", 3, status=410)["code"], "plugin_missing")
        replacement = self.install(SAMPLES / "studio-v1")
        self.assertEqual(replacement["id"], package["id"])
        self.assertGreater(replacement["revision"], package["revision"])
        self.assertEqual(self.page(replacement, "GET", 0, status=403)["code"], "plugin_page_disabled")

    def test_retained_descriptor_digest_must_match_installation(self):
        package = self.install(SAMPLES / "studio-v1")
        self.switch(package, 0, True)
        root = Path(plugins.state()["plugins"][package["id"]]["root"])
        (root / "data-pages" / "overview.json").write_text("{}", encoding="utf-8")
        self.assertEqual(self.page(package, "GET", 1, status=409)["code"], "plugin_changed")
