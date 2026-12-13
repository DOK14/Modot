"""Exercise the native Atlas Workbench routes and the generated transport schema."""

from collections import OrderedDict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from loop import native_atlas, native_atlas_preview as preview, workbench, workbench_protocol

from atlas_core.engine import ATLAS_GRAPH_VERSION
from atlas_core.shared_projects import SharedProjects


_ROOT = Path(__file__).resolve().parents[1]
_CONVERSATION = "atlas-session"
_BASE_ROUTE = f"/api/v2/conversations/threads/{_CONVERSATION}"
_SCOPE = {"scopeRevision": ["Scope-1"], "resourceId": ["code-main"]}
_EXPECTED_AUTHORITY = (_CONVERSATION, "code-main", "Scope-1")


class NativeAtlasProtocolTests(unittest.TestCase):
    def setUp(self):
        self.authority = self.enterContext(patch.object(native_atlas, "authority", return_value={
            "path": "checkout", "projectId": "project", "conversationId": _CONVERSATION,
            "resourceId": "code-main", "scopeRevision": "Scope-1",
        }))
        self.enterContext(patch.object(native_atlas, "_recheck"))
        self.enterContext(patch.object(preview, "_VIEWS", OrderedDict()))
        self.enterContext(patch("loop.projects.conversation", return_value={"id": _CONVERSATION}))
        self.enterContext(patch.object(workbench, "_ATLAS_PAGE_CHARS", 4))
        self.graph_revision = "a" * 64
        self.make_view = self.enterContext(patch.object(preview, "_make_view", return_value=SimpleNamespace(
            revision=self.graph_revision, pages={"overview": "待复查 🔎ABCD"}, timeline_sources=(),
        )))

    def request(self, tail, query):
        return workbench.handle("GET", f"{_BASE_ROUTE}/{tail}", query, {}, None)

    def test_route_passes_the_page_cursor_and_scope(self):
        query = {**_SCOPE, "section": ["overview"]}
        status, first = self.request("atlas-preview", query)
        self.assertEqual((status, first["chunk"], first["nextOffset"]), (200, "待复查 ", 4))
        status, second = self.request("atlas-preview", {
            **query, "offset": ["4"], "pageRevision": [first["pageRevision"]],
        })
        self.assertEqual((status, second["chunk"], second["nextOffset"]), (200, "🔎ABC", 8))
        self.make_view.assert_called_once_with(self.authority.return_value, "working")
        self.authority.assert_called_with(*_EXPECTED_AUTHORITY)

    def test_retired_graph_endpoints_do_not_dispatch(self):
        for endpoint in ("atlas", "atlas-source", "atlas-master-diff", "atlas-sidecar"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(self.request(endpoint, _SCOPE)[0], 404)
        self.make_view.assert_not_called()

    def test_route_returns_continuation_conflict_or_denial_without_a_chunk(self):
        query = {**_SCOPE, "section": ["overview"], "offset": ["4"], "pageRevision": ["a" * 64]}
        status, body = self.request("atlas-preview", query)
        self.assertEqual((status, body["code"]), (409, "atlas_changed"))
        self.assertNotIn("chunk", body)
        self.authority.side_effect = workbench.Problem("resource_denied", "已撤权", 403)
        status, body = self.request("atlas-preview", query)
        self.assertEqual((status, body["code"]), (403, "resource_denied"))
        self.assertNotIn("chunk", body)

    def test_invalid_requests_cannot_redirect_the_runtime_or_fetch_source(self):
        query = {**_SCOPE, "section": ["overview"]}
        for change in (
            {"section": ["unknown"]}, {"section": ["receipts"]}, {"runId": ["unrelated"]},
            {"scopeRevision": ["Scope-1", "Scope-2"]}, {"resourceId": [""]},
            {"offset": ["128"]}, {"offset": ["-128"], "pageRevision": ["0" * 64]},
            {"scope": ["origin/master"]}, {"section": ["diff"]},
            {"projectRoot": ["C:/private"]},
        ):
            with self.subTest(change=change):
                status, body = self.request("atlas-preview", {**query, **change})
                self.assertEqual(status, 400, body)
        self.assertEqual(workbench.handle("POST", f"{_BASE_ROUTE}/atlas-preview", {}, {}, None)[0], 404)
        self.authority.assert_not_called()

    def test_source_and_receipts_use_only_the_current_graph_revision(self):
        self.assertEqual(self.request("atlas-preview", {**_SCOPE, "section": ["overview"]})[0], 200)
        query = {**_SCOPE, "revision": [self.graph_revision]}
        source = {**query, "section": ["source"], "symbolId": ["src/main.py#serve"]}
        with (patch.object(preview, "_source", return_value={"path": "src/main.py"}) as read,
              patch.object(preview.atlas_observations, "retained_receipts", return_value=[]) as receipts):
            self.assertEqual(self.request("atlas-preview", source), (200, {"path": "src/main.py"}))
            read.assert_called_once_with(self.authority.return_value, self.make_view.return_value, "src/main.py#serve")
            status, body = self.request("atlas-preview", {**source, "path": ["../secret.py"]})
            self.assertEqual((status, body["code"]), (400, "atlas_arguments"))
            read.assert_called_once()
            check = {**query, "section": ["receipts"], "runId": ["old-run"]}
            self.assertEqual(self.request("atlas-preview", check), (200, {"runId": "old-run", "receipts": []}))
            receipts.assert_called_once_with(self.authority.return_value, "old-run")
            status, body = self.request("atlas-preview", {**check, "revision": ["b" * 64]})
            self.assertEqual((status, body["code"]), (409, "atlas_changed"))
            receipts.assert_called_once()

    def test_generated_types_use_the_active_transport_shapes(self):
        subprocess.run(
            [sys.executable, "-B", str(_ROOT / "tools" / "generate_workbench_protocol.py"), "--check"],
            cwd=_ROOT, check=True, capture_output=True,
        )
        defs = workbench_protocol.SCHEMA["$defs"]
        self.assertNotIn("NativeAtlasView", defs)
        self.assertEqual(defs["NativeAtlasPage"]["properties"]["pageRevision"]["$ref"], "#/$defs/NativeAtlasSha256")
        self.assertEqual(defs["NativeAtlasSource"]["properties"]["startLine"]["type"], "integer")
        self.assertEqual(defs["NativeAtlasSource"]["properties"]["historical"]["type"], "boolean")
        self.assertEqual(defs["NativeAtlasCheckReceipts"]["properties"]["receipts"]["items"]["$ref"],
                         "#/$defs/NativeAtlasCheckReceipt")
        self.assertEqual(defs["NativeAtlasCheckReceipt"]["properties"]["outcome"]["enum"], ["passed", "failed"])


class NativeAtlasComparisonTests(unittest.TestCase):
    def setUp(self):
        self.git = workbench.git_exe()
        if not self.git:
            self.skipTest("requires the local Workbench Git runtime")
        # The turn ledger nests content hashes. A short fixture preserves the ordinary
        # Windows temporary-directory cleanup used for Git's read-only objects.
        temp_root = Path.home() if os.name == "nt" else None
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="a-", dir=temp_root))).resolve()
        self.root = home / "checkout"
        self.root.mkdir()
        self.data = home / "workbench"
        self.data.mkdir()
        self.cache = home / "atlas-cache"
        self.enterContext(patch.dict("os.environ", {"MODOT_ATLAS_SHARED_CACHE": str(self.cache),
                                                     "HARNESS_INDEX_DIR": str(home / "i")}))
        self.enterContext(patch.object(workbench, "home", return_value=self.data))
        self.enterContext(patch.object(preview, "_VIEWS", OrderedDict()))
        self.enterContext(patch.object(native_atlas, "_host_runtime", return_value=None))
        self.auth = {
            "path": str(self.root), "projectId": "project", "conversationId": _CONVERSATION,
            "resourceId": "code-main", "scopeRevision": "Scope-1",
        }
        self.authority = self.enterContext(patch.object(native_atlas, "authority", return_value=self.auth))

        self.run_git("init", "--initial-branch=master")
        self.write("main.py", "def target():\n    return 'master'\n\ndef peer():\n    return 1\n")
        self.write("related.py", "from main import target\n\ndef related():\n    return target()\n")
        self.write("removed.py", "def original():\n    return 'removed'\n")
        self.run_git("add", ".")
        self.commit()
        self.run_git("checkout", "-b", "feature")
        self.write("main.py", "def target():\n    return 'branch'\n\ndef peer():\n    return 1\n")
        self.run_git("add", "main.py")
        self.commit()
        self.write("main.py", "def target():\n    return 'worktree'\n\ndef peer():\n    return 2\n")
        self.write("added.py", "def added():\n    return 'added'\n")
        (self.root / "removed.py").unlink()

    def run_git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}
        subprocess.run([self.git, "-C", str(self.root), *args], check=True, capture_output=True, env=env)

    def commit(self):
        self.run_git("-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid",
                     "commit", "-m", "Record comparison fixture")

    def write(self, path, source):
        (self.root / path).write_text(source, encoding="utf-8")

    def request(self, **args):
        query = {**_SCOPE, **{key: [value] for key, value in args.items()}}
        return workbench.handle("GET", f"{_BASE_ROUTE}/atlas-preview", query, {}, None)

    def read(self, section, **args):
        chunks, cursor = [], {}
        while True:
            status, page = self.request(section=section, **args, **cursor)
            self.assertEqual(status, 200, page)
            chunks.append(page["chunk"])
            if page["nextOffset"] is None:
                return json.loads("".join(chunks))
            cursor = {"offset": str(page["nextOffset"]), "pageRevision": page["pageRevision"]}

    def test_diff_and_symbol_views_use_the_selected_git_base_and_live_revision(self):
        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            working = self.read("overview", scope="working")
            master = self.read("overview", scope="master")
            self.assertTrue(working["canCompareMaster"])
            self.assertEqual(master["activeScope"], "master")
            self.assertNotEqual(working["revision"], master["revision"])
            store = SharedProjects(self.cache)
            shared = store.read(store.project_id(self.root))["graph"]
            self.assertEqual(shared["scope"]["baseRevision"], working["scope"]["baseRevision"])
            self.assertNotEqual(shared["scope"]["baseRevision"], master["scope"]["baseRevision"])

            query = {"scope": "master", "revision": master["revision"]}
            whole = self.read("diff", **query, path="main.py")["text"]
            self.assertIn("-    return 'master'", whole)
            self.assertIn("+    return 'worktree'", whole)
            diff_working = self.read("diff", scope="working", revision=working["revision"], path="main.py")["text"]
            self.assertIn("-    return 'branch'", diff_working)
            self.assertNotIn("-    return 'master'", diff_working)
            self.assertIn("--- /dev/null", self.read("diff", **query, path="added.py")["text"])
            self.assertIn("+++ /dev/null", self.read("diff", **query, path="removed.py")["text"])

            file_symbols = self.read("fileSymbols", **query, path="main.py")
            self.assertEqual({row["name"] for row in file_symbols["nodes"]}, {"target", "peer"})
            self.assertEqual({row["name"] for row in file_symbols["peerNodes"]}, {"related"})
            target = next(row for row in file_symbols["nodes"] if row["name"] == "target")
            symbol_diff = self.read("symbolDiff", **query, symbolId=target["id"])["text"]
            self.assertIn("-    return 'master'", symbol_diff)
            self.assertIn("+    return 'worktree'", symbol_diff)
            self.assertNotIn("return 2", symbol_diff)
            status, result = self.request(section="search", **query, query="target", filter="all")
            self.assertEqual(status, 200, result)
            self.assertIn(target["id"], {row["id"] for row in result["results"]})

            status, body = self.request(section="diff", scope="working", revision=master["revision"], path="main.py")
            self.assertEqual((status, body["code"]), (409, "atlas_changed"))
            self.write("main.py", "def target():\n    return 'stale'\n")
            status, body = self.request(section="diff", **query, path="main.py")
            self.assertEqual((status, body["code"]), (409, "atlas_changed"))
            self.assertNotIn("chunk", body)

    def test_diff_continuations_bind_to_one_path_and_recheck_authority(self):
        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            view = self.read("overview")
            query = {"section": "diff", "revision": view["revision"]}
            with patch.object(workbench, "_ATLAS_PAGE_CHARS", 12):
                status, first = self.request(**query, path="main.py")
                self.assertEqual(status, 200, first)
                cursor = {"offset": str(first["nextOffset"]), "pageRevision": first["pageRevision"]}
                status, body = self.request(**query, **cursor, path="added.py")
                self.assertEqual((status, body["code"]), (409, "atlas_changed"))
                self.authority.side_effect = workbench.Problem("resource_denied", "已撤权", 403)
                status, body = self.request(**query, **cursor, path="main.py")
                self.assertEqual((status, body["code"]), (403, "resource_denied"))
                self.assertNotIn("chunk", body)

    def test_working_graph_remains_available_without_local_master(self):
        self.run_git("branch", "-d", "master")
        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            self.assertFalse(self.read("overview")["canCompareMaster"])
            status, body = self.request(section="overview", scope="master")
            self.assertEqual((status, body["code"]), (409, "atlas_master_missing"))

    def test_retained_run_and_task_never_read_replacement_live_code(self):
        from loop import change_history, change_ranges

        run = "run-stored"
        with change_history.database() as db:
            original = change_ranges.meta(db, b"def historical():\n    return 'prior'\n")
            checked = change_ranges.meta(db, b"def historical():\n    return 'checked'\n")
            snapshot = change_history.store_snapshot(db, {"files": {"main.py": original}, "coverage": "complete"})
            db.execute("INSERT INTO baselines VALUES(?,?,?)", (_CONVERSATION, "code-main", snapshot))
            db.execute("INSERT INTO run_baselines VALUES(?,?,?,?)", (_CONVERSATION, "code-main", run, snapshot))
            change = {
                "id": "stored-edit", "resourceId": "code-main", "resourcePath": self.auth["path"],
                "state": "observed", "source": {"runId": run}, "after": "verified-writeback",
                "started": 5, "observationOrder": 1,
                "files": [{"path": "main.py", "before": original, "after": checked,
                           "status": "modified", "attribution": "verified_file_write"}],
            }
            db.execute("INSERT INTO changes(id,thread,data) VALUES(?,?,?)",
                       (change["id"], _CONVERSATION, json.dumps(change)))
        with (patch("loop.projects.conversation", return_value={"id": _CONVERSATION}),
              patch.object(change_ranges, "resource", return_value={"path": self.auth["path"]}),
              patch.object(change_history, "authorize")):
            working = self.read("overview")
            self.assertEqual([scope["id"] for scope in working["timeline"]["retainedScopes"]],
                             ["task", f"run:{run}"])
            self.write("main.py", "def historical():\n    return 'replacement'\n")
            for scope in ("task", f"run:{run}"):
                with self.subTest(scope=scope):
                    graph = self.read("overview", scope=scope)
                    args = {"scope": scope, "revision": graph["revision"]}
                    nodes = self.read("fileSymbols", **args, path="main.py")["nodes"]
                    symbol = next(node["id"] for node in nodes if node["name"] == "historical")
                    status, source = self.request(section="source", **args, symbolId=symbol)
                    self.assertEqual(status, 200, source)
                    self.assertTrue(source["historical"])
                    self.assertIn("'checked'", source["text"])
                    diff = self.read("diff", **args, path="main.py")["text"]
                    self.assertIn("-    return 'prior'", diff)
                    self.assertIn("+    return 'checked'", diff)
                    self.assertNotIn("replacement", diff)
            store = SharedProjects(self.cache)
            first = store.read(store.project_id(self.root))["graph"]
            self.assertEqual(first["scope"]["baseRevision"], working["scope"]["baseRevision"])

    def test_ledger_baseline_and_topics_are_scoped_by_conversation_and_revision(self):
        from loop import atlas_annotations

        with (
            patch("loop.projects.conversation", return_value={"id": _CONVERSATION}),
            patch("atlas_core.turns._now_iso", return_value="2026-12-10T00:00:00Z"),
        ):
            saved = atlas_annotations.pin_baseline(self.auth, "起点")
            self.assertTrue(saved["ok"])
            self.write("main.py", "def target():\n    return 'first_turn'\n")
            first = atlas_annotations.record_turn(self.auth, title="实现第一步", kind="fix", topic_title="旧任务",
                                                  before_after={"before": "原结果", "after": "第一步结果"})
            self.write("main.py", "def target():\n    return 'second_turn'\n")
            second = atlas_annotations.record_turn(self.auth, title="实现第二步", kind="fix", topic_id=first["topicId"])
            self.assertFalse(self.read("overview")["timeline"]["hasUnrecorded"])
            self.write("main.py", "def target():\n    return 'not_recorded'\n")
            working = self.read("overview")
            timeline = working["timeline"]
            self.assertEqual(timeline["baseline"]["title"], "起点")
            self.assertEqual(timeline["batches"][0]["turnCount"], 2)
            self.assertTrue(timeline["hasUnrecorded"])

            for scope, old, new in (
                ("baseline", "worktree", "not_recorded"),
                ("unrecorded", "second_turn", "not_recorded"),
                (f"turn:{first['turnId']}", "worktree", "first_turn"),
                (f"turn:{second['turnId']}", "first_turn", "second_turn"),
                (f"topic:{first['topicId']}", "worktree", "second_turn"),
            ):
                graph = self.read("overview", scope=scope)
                self.assertEqual(graph["activeScope"], scope)
                args = {"scope": scope, "revision": graph["revision"]}
                diff = self.read("diff", **args, path="main.py")["text"]
                self.assertIn(f"-    return '{old}'", diff)
                self.assertIn(f"+    return '{new}'", diff)
                nodes = self.read("fileSymbols", **args, path="main.py")["nodes"]
                symbol = next(node["id"] for node in nodes if node["name"] == "target")
                status, source = self.request(section="source", **args, symbolId=symbol)
                self.assertEqual(status, 200, source)
                self.assertEqual(source["historical"], scope.startswith(("turn:", "topic:")))
                self.assertIn(new, source["text"])
            atlas_annotations.pin_baseline(self.auth, "新起点")
            self.write("main.py", "def target():\n    return 'after_second_pin'\n")
            unrecorded = self.read("overview", scope="unrecorded")
            diff = self.read("diff", path="main.py", scope="unrecorded", revision=unrecorded["revision"])["text"]
            self.assertIn("-    return 'not_recorded'", diff)
            self.assertIn("+    return 'after_second_pin'", diff)
            other = {**self.auth, "resourceId": "code-second"}
            self.authority.return_value = other
            status, body = self.request(section="overview", resourceId=other["resourceId"],
                                        scope=f"turn:{first['turnId']}")
            self.assertEqual((status, body["code"]), (404, "atlas_turn_missing"))


class SidecarWritebackDispatchTests(unittest.TestCase):
    def test_dispatch_uses_published_paths_in_original_authorized_checkout(self):
        from loop import atlas_sidecar, native_atlas, projects

        data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        directory = data / _CONVERSATION
        directory.mkdir()
        root = str(data / "code")
        auth = dict(path=root, conversationId=_CONVERSATION, resourceId="code-main", scopeRevision="Scope-1")
        receipts = [
            dict(resourceId="code-main", state="published", paths=["server.py", "README.md"]),
            dict(resourceId="code-main", state="retained", paths=["draft.py"]),
            dict(resourceId="other-directory", state="published", paths=["miss.py"]),
        ]
        (directory / "session.json").write_text(
            json.dumps(dict(projectWritebackRunId="run-7", projectWriteback=receipts)), encoding="utf-8",
        )
        selected = dict(revision="Scope-1", lastRun={"resources": [{"id": "code-main", "kind": "code", "path": root}]})
        scope = self.enterContext(patch.object(projects, "scope", return_value=selected))
        authority = self.enterContext(patch.object(native_atlas, "authority", return_value=auth))
        schedule = self.enterContext(patch.object(atlas_sidecar, "maybe_schedule"))
        self.enterContext(patch.object(native_atlas.baseline, "read_snapshot_guard", return_value=lambda path: False))
        native_atlas.sidecar_after_writeback(directory, "older-run")
        scope.assert_not_called()
        native_atlas.sidecar_after_writeback(directory, "run-7")
        schedule.assert_called_once_with(auth, mode="incremental", changed_files=("server.py",))
        authority.assert_called_once_with(*_EXPECTED_AUTHORITY)
        authority.return_value = {**auth, "path": str(data / "switched")}
        native_atlas.sidecar_after_writeback(directory, "run-7")
        schedule.assert_called_once()


class SharedAtlasProtocolTests(unittest.TestCase):
    def test_unbound_library_previews_only_the_selected_checkout_snapshot(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cache = home / "atlas-cache"
        self.enterContext(patch.dict("os.environ", {"MODOT_ATLAS_SHARED_CACHE": str(cache)}))
        self.enterContext(patch.object(preview.native_atlas, "authority", side_effect=AssertionError("No bound session")))
        store = SharedProjects(cache)
        first, second = home / "main", home / "second"
        first.mkdir()
        second.mkdir()
        for checkout, host in ((first, "Codex"), (second, "Antigravity")):
            store.publish(checkout, {
                "version": ATLAS_GRAPH_VERSION, "scope": {},
                "overview": {"files": [{"path": f"{checkout.name}.py"}], "impact": {"changedFileCount": 0}},
                "symbols": {"nodes": [], "edges": []},
            }, host=host)
        base = "/api/v2/atlas/shared-projects"
        status, listing = workbench.handle("GET", base, {}, {}, None)
        self.assertEqual(status, 200)
        self.assertEqual({item["host"] for item in listing["projects"]}, {"Codex", "Antigravity"})
        selected = next(item for item in listing["projects"] if item["host"] == "Codex")
        route = base + "/" + selected["id"]
        args = {"section": ["overview"], "revision": [selected["revision"]]}
        status, data = workbench.handle("GET", route, args, {}, None)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data["chunk"])["overview"]["files"], [{"path": "main.py"}])
        self.assertEqual(workbench.handle("GET", route, {**args, "revision": ["0" * 64]}, {}, None)[0], 409)
        self.assertEqual(workbench.handle("POST", route + "/open", {}, {}, None)[0], 400)

        # Removing one checkout makes it unavailable; prune removes only unavailable entries.
        second.rmdir()
        status, listed = workbench.handle("GET", base, {}, {}, None)
        self.assertEqual(status, 200)
        by_name = {item["name"]: item["available"] for item in listed["projects"]}
        self.assertEqual(by_name, {"main": True, "second": False})
        self.assertEqual(workbench.handle("POST", base + "/prune", {}, {}, None)[0], 400)
        status, pruned = workbench.handle("POST", base + "/prune", {}, {"confirm": True}, None)
        self.assertEqual(status, 200)
        self.assertEqual(pruned, {"removed": 1, "remaining": 1})
        status, after = workbench.handle("GET", base, {}, {}, None)
        self.assertEqual([item["name"] for item in after["projects"]], ["main"])

    def test_sidecar_and_baseline_schemas_accept_server_request_id(self):
        from loop.workbench_protocol import SCHEMA

        for name in ("NativeAtlasSidecarStatus", "NativeAtlasBaseline", "AtlasSharedOpened", "AtlasSharedPruned"):
            definition = SCHEMA["$defs"][name]
            self.assertIn("request_id", definition["properties"])
            self.assertEqual(definition["properties"]["request_id"], {"type": "string"})
            self.assertNotIn("request_id", definition["required"])
        self.assertIs(SCHEMA["$defs"]["NativeAtlasSidecarStatus"]["additionalProperties"], False)
        self.assertIs(SCHEMA["$defs"]["NativeAtlasBaseline"]["additionalProperties"], False)
        self.assertIs(SCHEMA["$defs"]["AtlasSharedPruned"]["additionalProperties"], False)


if __name__ == "__main__":
    unittest.main()
