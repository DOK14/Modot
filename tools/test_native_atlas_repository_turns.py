"""Read repository turns through the real Modot conversation and Atlas routes."""

from collections import OrderedDict
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from loop import atlas_annotations, native_atlas, native_atlas_preview as preview, project_workroom, workbench as W


class NativeAtlasRepositoryTurns(unittest.TestCase):
    def setUp(self):
        self.git = W.git_exe()
        if not self.git:
            self.skipTest("requires the local Workbench Git runtime")
        # Keep the content-addressed ledger's nested filenames short on Windows.
        home = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="ar-", dir=Path.home() if os.name == "nt" else None,
        ))).resolve()
        self.home = home / "workbench"
        self.home.mkdir()
        self.index = home / "i"
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_INDEX_DIR": str(self.index), "MODOT_ATLAS_SHARED_CACHE": str(home / "cache"),
        }))
        self.enterContext(patch.object(W, "home", return_value=self.home))
        self.enterContext(patch.object(preview, "_VIEWS", OrderedDict()))
        self.enterContext(patch.object(native_atlas, "_host_runtime", return_value=None))
        self.a, self.b, self.c = (home / letter / "repo" for letter in "ABC")
        self.init_repo(self.a)
        self.b.parent.mkdir()
        self.command(self.a, "worktree", "add", "-b", "feature", str(self.b))
        self.names = {}
        self.register("A", self.a)
        self.register("B", self.b)

    def command(self, path, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}
        subprocess.run([self.git, "-C", str(path), *args], check=True, capture_output=True, env=env)

    def init_repo(self, root):
        root.mkdir(parents=True)
        self.command(root, "init", "--initial-branch=master")
        (root / "app.py").write_text("def value(): return 'base'\n", encoding="utf-8")
        self.command(root, "add", "app.py")
        self.command(root, "-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
                     "commit", "-m", "baseline")

    def register(self, name, root):
        self.names[name] = root
        rid = "code"
        item = dict(id=rid, name="repo", kind="code", path=str(root), permission="read")

        def add(data):
            data.setdefault("projects", {})[name] = dict(id=name, name="同名项目", resources={rid: item})
            data["threads"][name] = dict(
                id=name, title=f"对话 {name}", projectless=True, projectId=name, resourceIds=[rid],
            )

        W.change_registry(add)

    def auth(self, name):
        context = project_workroom.context(name)
        return native_atlas.authority(name, "code", context["scopeRevision"])

    def record(self, name):
        text = f"def value(): return '{name}_saved'\ndef only_{name}(): return value()\n"
        (self.names[name] / "app.py").write_text(text, encoding="utf-8")
        # IDs on different ledgers can collide. This only fixes the generated suffix.
        with patch("atlas_core.turns.uuid4", return_value=UUID("aabbccdd-1111-2222-3333-444455556666")):
            return atlas_annotations.record_turn(self.auth(name), title=f"{name}轮", kind="fix")["turnId"]

    def request(self, section, **params):
        args = dict(resourceId="code", scopeRevision=self.auth("A")["scopeRevision"], section=section, **params)
        return W.handle("GET", "/api/v2/conversations/threads/A/atlas-preview",
                        {key: [str(val)] for key, val in args.items()}, {}, None)

    def page(self, section, **params):
        chunks = []
        while True:
            status, answer = self.request(section, **params)
            self.assertEqual(status, 200, answer)
            chunks.append(answer["chunk"])
            if answer["nextOffset"] is None:
                return json.loads("".join(chunks))
            params.update(offset=answer["nextOffset"], pageRevision=answer["pageRevision"])

    def test_same_id_across_worktrees_and_conversations_keeps_source_while_another_repo_stays_out(self):
        self.init_repo(self.c)
        self.register("C", self.c)
        self.register("D", self.a)
        self.register("empty", self.b)
        ids = {self.record(name) for name in "ABCD"}
        self.assertEqual(len(ids), 1)
        turn_id = ids.pop()
        (self.b / "app.py").write_text("def live_only(): return 'B_unrecorded'\n", encoding="utf-8")
        before = set((self.index / "atlas-turns").iterdir())
        working = self.page("overview")
        self.assertEqual(before, set((self.index / "atlas-turns").iterdir()))
        choices = {row["title"]: row["scopeId"] for row in working["timeline"]["repositoryTurns"]}
        self.assertEqual({"A轮", "B轮", "D轮"}, choices.keys())
        self.assertEqual("turn:" + turn_id, choices["A轮"])
        self.assertNotEqual(choices["B轮"], choices["D轮"])
        self.assertRegex(choices["B轮"], rf"^repo:[a-f0-9]{{64}}:{turn_id}$")
        for name in "BDA":
            scope = choices[f"{name}轮"]
            graph = self.page("overview", scope=scope)
            self.assertEqual((graph["runId"], graph["activeScope"]), ("A", scope))
            self.assertEqual(graph["overview"]["turn"]["scopeId"], scope)
            self.assertEqual(graph["scope"]["projectRoot"], str(self.names[name]))
            self.assertEqual(working["timeline"]["batches"], graph["timeline"]["batches"])
            self.assertEqual(working["timeline"]["repositoryTurns"], graph["timeline"]["repositoryTurns"])
            query = dict(scope=scope, revision=graph["revision"])
            status, source = self.request("source", symbolId="app.py#value", **query)
            self.assertEqual((status, source["historical"]), (200, True))
            self.assertIn(f"'{name}_saved'", source["text"])
            for section, key in (("diff", {"path": "app.py"}), ("symbolDiff", {"symbolId": "app.py#value"})):
                diff = self.page(section, **key, **query)["text"]
                self.assertIn("'base'", diff)
                self.assertIn(f"'{name}_saved'", diff)
            status, results = self.request("search", query=f"only_{name}", **query)
            self.assertEqual(status, 200)
            self.assertTrue(results["totalMatched"])
            for section, keys in (("symbols", {}), ("fileSymbols", {"path": "app.py"})):
                nodes = self.page(section, **keys, **query)["nodes"]
                self.assertIn(f"only_{name}", {n["name"] for n in nodes})
        self.assertIn("B_unrecorded", (self.b / "app.py").read_text(encoding="utf-8"))

    def test_revocation_rechecks_cached_pages_and_fresh_menu(self):
        self.record("B")
        item, = self.page("overview")["timeline"]["repositoryTurns"]
        graph = self.page("overview", scope=item["scopeId"])
        query = dict(scope=item["scopeId"], revision=graph["revision"])
        with patch.object(W, "_ATLAS_PAGE_CHARS", 64):
            status, page = self.request("symbols", **query)
        self.assertEqual(status, 200)
        self.assertIsNotNone(page["nextOffset"])
        W.change_registry(lambda data: data["threads"]["B"].update(resourceIds=[]))
        for section, extra in (
            ("source", {"symbolId": "app.py#value"}), ("search", {"query": "only_B"}),
            ("diff", {"path": "app.py"}), ("fileSymbols", {"path": "app.py"}),
            ("symbols", {"offset": page["nextOffset"], "pageRevision": page["pageRevision"]}),
        ):
            status, answer = self.request(section, **query, **extra)
            self.assertEqual((status, answer["code"]), (403, "resource_denied"))
        self.assertEqual(self.page("overview")["timeline"]["repositoryTurns"], [])
        status, answer = self.request("overview", scope=item["scopeId"])
        self.assertEqual((status, answer["code"]), (404, "atlas_turn_missing"))

    def test_archive_blocks_cached_history_even_when_project_remains_readable(self):
        self.record("B")
        item, = self.page("overview")["timeline"]["repositoryTurns"]
        with patch.object(W, "_ATLAS_PAGE_CHARS", 64):
            status, part = self.request("overview", scope=item["scopeId"])
        self.assertEqual(status, 200)
        W.change_registry(lambda data: data["threads"]["B"].update(archived=True))
        status, answer = self.request("overview", scope=item["scopeId"], offset=part["nextOffset"],
                                      pageRevision=part["pageRevision"])
        self.assertEqual((status, answer["code"]), (403, "resource_denied"))
        self.assertEqual(self.page("overview")["timeline"]["repositoryTurns"], [])

    def test_deleted_source_rejects_its_cached_graph_without_rebinding_the_entry(self):
        turn = self.record("A")
        self.record("B")
        graph = self.page("overview", scope="turn:" + turn)
        selected = next(row["scopeId"] for row in graph["timeline"]["repositoryTurns"] if not row["current"])
        other = self.page("overview", scope=selected)
        W.change_registry(lambda data: data["threads"].pop("B"))
        status, error = self.request("source", scope=selected, revision=other["revision"], symbolId="app.py#value")
        self.assertEqual((status, error["code"]), (403, "resource_denied"))
        status, error = self.request("overview", scope=selected)
        self.assertEqual((status, error["code"]), (404, "atlas_turn_missing"))
        status, source = self.request("source", scope="turn:" + turn, revision=graph["revision"], symbolId="app.py#value")
        self.assertEqual(status, 200)
        self.assertIn("'A_saved'", source["text"])
        row, = self.page("overview")["timeline"]["repositoryTurns"]
        self.assertEqual((row["title"], row["current"]), ("A轮", True))

    def test_unrecorded_sessions_do_not_open_workrooms_or_initialize_ledgers(self):
        for n in range(12):
            self.register(f"other-{n}", self.a)
        auth = self.auth("A")
        with (patch.object(project_workroom, "context", wraps=project_workroom.context) as context,
              patch.object(native_atlas, "_git", wraps=native_atlas._git) as git):
            self.assertEqual(([], {}), preview._repository_sources(auth))
        context.assert_not_called()
        git.assert_not_called()
        self.assertFalse((self.index / "atlas-turns").exists())

    def test_worktree_binding_is_only_visible_while_it_is_the_active_root(self):
        # The project retains its local path even while the chat uses a linked checkout.
        self.register("linked", self.a)
        binding = dict(id="checkout-b", projectId="linked", sourcePath=str(self.a),
                       path=str(self.b), active=True, used=True)
        W.change_registry(lambda data: data["threads"]["linked"].update(codeWorktrees={"code": binding}))
        context = project_workroom.context("linked")
        source = native_atlas.authority("linked", "checkout-b", context["scopeRevision"])
        self.assertEqual(source["path"], str(self.b))
        (self.b / "app.py").write_text("def value(): return 'branch'\n", encoding="utf-8")
        atlas_annotations.record_turn(source, title="绑定工作树", kind="fix")
        row, = self.page("overview")["timeline"]["repositoryTurns"]
        self.assertEqual(row["title"], "绑定工作树")
        W.change_registry(lambda data: data["threads"]["linked"]["codeWorktrees"]["code"].update(active=False))
        self.assertEqual(self.page("overview")["timeline"]["repositoryTurns"], [])
        status, error = self.request("overview", scope=row["scopeId"])
        self.assertEqual((status, error["code"]), (404, "atlas_turn_missing"))


if __name__ == "__main__":
    unittest.main()
