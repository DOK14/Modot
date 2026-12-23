"""Exercise the native Atlas Workbench routes and the generated transport schema."""

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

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

    def test_extra_search_matches_do_not_displace_existing_results(self):
        view = self.make_view.return_value
        view.overview = dict(
            modules=[dict(id="mail", name="邮件", facts=["read"], capabilities=["read", "queue"])],
            submodules=[dict(id="service", moduleId="mail", name="接口", facts=["read"])],
            files=[dict(path="service.py")],
        )
        nodes = [dict(id=f"fn{i}", name=f"read_{i}", path="service.py", startLine=i + 1)
                 for i in range(40)]
        view.symbols = dict(nodes=[dict(id="note", name="info", path="service.py", startLine=45,
                                        doc="read", summary="queue"), *nodes])
        self.assertEqual(self.request("atlas-preview", {**_SCOPE, "section": ["overview"]})[0], 200)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = home / "checkout"
        root.mkdir()
        (root / ".git").mkdir()
        store = SharedProjects(home / "cache")
        project = store.publish(root, dict(version=ATLAS_GRAPH_VERSION, overview=view.overview,
                                           symbols=view.symbols), host="Codex")
        self.enterContext(patch("loop.atlas_shared.SharedProjects", return_value=store))
        # 对照两种入口原本的优先项。共享预览搜源码注释，会话图搜模块事实。
        for url, base, leading in [
            (f"{_BASE_ROUTE}/atlas-preview", {**_SCOPE, "revision": [view.revision]}, ["mail", "service"]),
            ("/api/v2/atlas/shared-projects/" + project["id"], {"revision": [project["revision"]]}, ["mail", "note"]),
        ]:
            with self.subTest(url=url):
                query = {**base, "section": ["search"], "query": ["read"]}
                status, result = workbench.handle("GET", url, query, {}, None)
                self.assertEqual(status, 200)
                self.assertEqual(result["totalMatched"], 43)
                self.assertEqual([row["id"] for row in result["results"]],
                                 leading + [f"fn{i}" for i in range(38)])
                query["query"] = ["queue"]
                _, result = workbench.handle("GET", url, query, {}, None)
                self.assertCountEqual([row["id"] for row in result["results"]], ["mail", "note"])

    def test_search_preserves_source_and_annotations_with_and_without_checkout(self):
        view = self.make_view.return_value
        view.overview = dict(
            modules=[dict(id="billing", name="结算", summary="模块白话", scope="业务范围",
                          facts=["模块事实"], capabilities=["开具发票"])],
            submodules=[dict(id="queue", moduleId="billing", name="发件箱", summary="队列白话")],
            files=[dict(path="src/mail.py", facts=["文件事实"], summary="文件白话")],
        )
        view.symbols = dict(nodes=[
            dict(id="fn", path="src/mail.py", startLine=4, name="dispatch", qualifiedName="Mailer.send",
                 doc="原注释", summary="函数白话", change="modified"),
            dict(id="alone", path="src/mail.py", startLine=8, name="unused", orphan=True),
        ])
        self.assertEqual(self.request("atlas-preview", {**_SCOPE, "section": ["overview"]})[0], 200)
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = home / "checkout"
        root.mkdir()
        (root / ".git").mkdir()
        store = SharedProjects(home / "cache")
        project = store.publish(root, dict(version=ATLAS_GRAPH_VERSION, overview=view.overview,
                                           symbols=view.symbols), host="Codex", branch="main")
        shutil.rmtree(root)
        self.enterContext(patch("loop.atlas_shared.SharedProjects", return_value=store))
        self.enterContext(patch.object(store, "read", side_effect=AssertionError("full graph")))
        for url, base in [
            (f"{_BASE_ROUTE}/atlas-preview", {**_SCOPE, "revision": [view.revision]}),
            ("/api/v2/atlas/shared-projects/" + project["id"], {"revision": [project["revision"]]}),
        ]:
            def search(params):
                query = {**base, "section": ["search"], **params}
                status, result = workbench.handle("GET", url, query, {}, None)
                self.assertEqual(status, 200, result)
                if params.get("query") in (["原注释"], ["函数白话"]):
                    self.assertIn(params["query"][0], result["results"][0]["sub"])
                return [row["id"] for row in result["results"]]

            for expected, terms in [
                ("billing", ("模块白话", "业务范围", "模块事实", "开具发票")),
                ("queue", ("发件箱", "队列白话")),
                ("src/mail.py", ("文件白话", "文件事实")),
                ("fn", ("DISPATCH", "Mailer.send", "原注释", "函数白话")),
            ]:
                for term in terms:
                    with self.subTest(url=url, term=term):
                        self.assertEqual(search({"query": [term]}), [expected])
            for mode, expected in [("all", ["billing", "queue", "src/mail.py", "fn", "alone"]),
                                   ("changed", ["fn"]), ("orphan", ["alone"])]:
                with self.subTest(url=url, mode=mode):
                    self.assertEqual(search({"query": [""], "filter": [mode]}), expected)
                    self.assertEqual(search(parse_qs(f"filter={mode}&query=")), expected)

    def test_symbol_pages_keep_all_characters_between_batches(self):
        symbols = {"nodes": [{"id": i, "label": "📍中文"} for i in range(1025)],
                   "internalEdges": [], "unresolvedCount": 3}
        for encode in (preview._encode, preview._redact_and_dump_json):
            with self.subTest(encode=encode.__name__):
                pages = preview._SymbolPages(symbols, encode)
                offset, parts, args = 0, [], {}
                while offset is not None:
                    result = preview._page(pages, "revision", "symbols", args, offset, 211)
                    parts.append(result["chunk"])
                    args["pageRevision"] = result["pageRevision"]
                    offset = result["nextOffset"]
                self.assertEqual("".join(parts), encode(symbols))

    def test_route_passes_the_page_cursor_and_scope(self):
        query = {**_SCOPE, "section": ["overview"]}
        status, first = self.request("atlas-preview", query)
        self.assertEqual((status, first["chunk"], first["nextOffset"]), (200, "待复查 ", 4))
        status, second = self.request("atlas-preview", {
            **query, "offset": ["4"], "pageRevision": [first["pageRevision"]],
        })
        self.assertEqual((status, second["chunk"], second["nextOffset"]), (200, "🔎ABC", 8))
        self.make_view.assert_called_once_with(self.authority.return_value, "working", previous=None)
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

    def overlapping_opens(self, change=None):
        # 切走时首个 HTTP 请求仍在生成图谱。等第二个请求也选好工作树再放行。
        building, returning = Event(), Event()
        key, render = preview._view_key, preview._annotated_graph
        starts = []

        def selected(*args):
            if building.is_set():
                returning.set()
            return key(*args)

        def draw(*args, **kwargs):
            starts.append(args[1].after.snapshot.revision)
            if len(starts) == 1:
                building.set()
                self.assertTrue(returning.wait(10))
            return render(*args, **kwargs)

        with (patch("loop.projects.conversation", return_value={"id": _CONVERSATION}),
              patch.object(preview, "_view_key", selected),
              patch.object(preview, "_annotated_graph", draw),
              ThreadPoolExecutor(max_workers=2) as pool):
            first = pool.submit(self.request, section="overview")
            self.assertTrue(building.wait(10))
            if change:
                change()
            status, back = self.request(section="overview")
            self.assertEqual(status, 200, back)
            initial, page = first.result()
            self.assertEqual(initial, 200, page)
            self.assertEqual(preview._cached_view(key(self.auth)).revision,
                             json.loads(back["chunk"])["revision"])
            return page, back, starts

    def test_return_during_first_overview_shares_one_build_and_page_revision(self):
        page, back, starts = self.overlapping_opens()
        self.assertEqual(len(starts), 1)
        self.assertEqual(page["pageRevision"], back["pageRevision"])

    def test_concurrent_full_symbol_reads_build_once_without_blocking_another_view(self):
        building, second_reader, resume = Event(), Event(), Event()
        build, cached = preview._SymbolPages.__init__, preview._cached_view
        starts = []

        def record(pages, symbols, encode):
            starts.append(id(symbols))
            if len(starts) == 1:
                building.set()
                self.assertTrue(resume.wait(10))
            build(pages, symbols, encode)

        def selected(key):
            view = cached(key)
            if building.is_set() and key == preview._view_key(self.auth):
                second_reader.set()
            return view

        with (patch("loop.projects.conversation", return_value={"id": _CONVERSATION}),
              patch.object(preview, "_cached_view", selected),
              patch.object(preview._SymbolPages, "__init__", record),
              ThreadPoolExecutor(max_workers=3) as pool):
            revision = self.read("overview")["revision"]
            master = self.read("overview", scope="master")["revision"]
            working_symbols = cached(preview._view_key(self.auth)).symbols
            master_symbols = cached(preview._view_key(self.auth, "master")).symbols
            self.read("fileSymbols", revision=revision, path="main.py")
            self.assertEqual(self.request(section="search", revision=revision, query="target")[0], 200)
            self.assertEqual(starts, [])
            first = pool.submit(self.read, "symbols", revision=revision)
            try:
                self.assertTrue(building.wait(5))
                second = pool.submit(self.read, "symbols", revision=revision)
                self.assertTrue(second_reader.wait(5))
                other = pool.submit(self.read, "symbols", revision=master, scope="master")
                self.assertEqual(other.result(timeout=5), master_symbols)
            finally:
                resume.set()
            self.assertEqual(first.result(), working_symbols)
            self.assertEqual(second.result(), working_symbols)
            self.assertEqual(self.read("symbols", revision=revision), working_symbols)
            self.assertEqual(starts, [id(working_symbols), id(master_symbols)])

    def test_return_after_completed_overview_reuses_only_unchanged_inputs(self):
        with (patch("loop.projects.conversation", return_value={"id": _CONVERSATION}),
              patch.object(preview, "_annotated_graph", wraps=preview._annotated_graph) as render,
              patch.object(native_atlas, "_live_sources", wraps=native_atlas._live_sources) as reads):
            first = self.read("overview")
            again = self.read("overview")
            self.assertEqual(again["revision"], first["revision"])
            self.assertEqual(render.call_count, 1)
            with patch.object(preview, "_queue_publication"):
                edit = {"resourceId": "code-main", "scopeRevision": "Scope-1", "revision": first["revision"],
                        "path": "added.py", "summary": "返回新增的内容"}
                status, result = workbench.handle("POST", f"{_BASE_ROUTE}/atlas-preview/annotation", {}, edit, None)
                self.assertEqual(status, 200, result)
            edited = self.read("overview")
            self.assertNotEqual(edited["revision"], first["revision"])
            self.assertIn("返回新增的内容", json.dumps(edited, ensure_ascii=False))
            self.run_git("add", ".")
            self.commit()
            clean = self.read("overview")
            self.assertNotEqual(clean["revision"], edited["revision"])
            self.assertEqual(clean["overview"]["impact"]["changedFileCount"], 0)
            self.assertEqual(render.call_count, 3)
            self.assertEqual(reads.call_count, 4)
            self.assertNotIn(preview._view_key(self.auth), preview._PENDING_VIEWS)

    def test_return_after_edit_during_build_shows_the_new_source(self):
        page, back, starts = self.overlapping_opens(
            lambda: self.write("added.py", "def other():\n    return 'other'\n"))
        self.assertEqual(len(set(starts)), 2)
        self.assertNotEqual(page["pageRevision"], back["pageRevision"])
        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            status, data = self.request(section="source", revision=json.loads(back["chunk"])["revision"],
                                        symbolId="added.py#other")
            self.assertEqual(status, 200, data)
            self.assertIn("def other()", data["text"])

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

    def test_retained_scopes_use_checkout_changes_and_separate_empty_runs(self):
        from loop import change_history, change_ranges

        owner = (_CONVERSATION, "code-main")
        with change_history.database() as db:
            original, edit = (change_ranges.meta(db, text) for text in (b"x = 1", b"x = 2"))
            snapshot = change_history.store_snapshot(db, {"files": {"main.py": original}, "coverage": "complete"})
            db.execute("INSERT INTO baselines VALUES(?,?,?)", (*owner, snapshot))
            for run in ("z-first", "a-reverted", "empty", "undated"):
                db.execute("INSERT INTO run_baselines VALUES(?,?,?,?)", (*owner, run, snapshot))
            for run in ("empty", "z-first", "not-retained"):
                db.execute("""INSERT INTO activity_runs(project,thread,run,title,started,finished,state)
                              VALUES(?,?,?,?,?,?,?)""", ("project", _CONVERSATION, run, run, 61, 63, "completed"))

            def record(run, at, versions=None, thread=_CONVERSATION, **overrides):
                files = [] if not versions else [dict(path="main.py", before=versions[0], after=versions[1],
                                                       status="modified", attribution="verified_file_write")]
                row = dict(id=str(at), resourceId="code-main", resourcePath=self.auth["path"],
                           source={"runId": run}, state="observed", after="snapshot", started=at,
                           finished=at+1, files=files)
                row.update(overrides)
                db.execute("INSERT INTO changes(id,thread,data) VALUES(?,?,?)", (row["id"], thread, json.dumps(row)))

            record("z-first", 10, (original, edit))
            record("writeback", 20, (edit, original), capturePaths=["main.py"])
            record("a-reverted", 30, (original, edit))
            record("a-reverted", 40, (edit, original))
            record("empty", 50)
            record("z-first", 70, (original, edit), resourcePath=str(self.root / "other"))
            record("empty", 80, (original, edit), resourceId="another-root")
            record("empty", 90, (original, edit), thread="another-thread")

        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            scopes = self.read("overview")["timeline"]["retainedScopes"]
        self.assertEqual([item["id"] for item in scopes],
                         ["task", "run:empty", "run:a-reverted", "run:writeback", "run:z-first", "run:undated"])
        task, empty, reverted, writeback, first, undated = scopes
        self.assertEqual([item["hasChanges"] for item in scopes], [False, False, False, True, True, False])
        self.assertEqual((task["timeKind"], task["firstAt"], task["latestAt"]),
                         ("change", "1970-01-01T00:00:10Z", "1970-01-01T00:00:41Z"))
        self.assertEqual((first["timeKind"], first["latestAt"]), ("change", "1970-01-01T00:00:11Z"))
        self.assertEqual((empty["timeKind"], empty["firstAt"], empty["latestAt"]),
                         ("run", "1970-01-01T00:01:01Z", "1970-01-01T00:01:03Z"))
        self.assertEqual(reverted["firstAt"], "1970-01-01T00:00:30Z")
        self.assertEqual(writeback["latestAt"], "1970-01-01T00:00:21Z")
        self.assertFalse(any(undated.get(key) for key in ("firstAt", "latestAt", "timeKind")))

    def test_retained_task_without_edits_uses_only_eligible_runs_in_execution_order(self):
        from loop import change_history

        owner = (_CONVERSATION, "code-main")
        with change_history.database() as db:
            for run, start in (("a-last", 10.5), ("z-first", 10.2), ("other", 99)):
                db.execute("""INSERT INTO activity_runs(project,thread,run,title,started,state)
                              VALUES(?,?,?,?,?,?)""", ("project", _CONVERSATION, run, run, start, "running"))
                if run != "other":
                    db.execute("INSERT INTO run_baselines VALUES(?,?,?,?)", (*owner, run, "snapshot"))

        with patch("loop.projects.conversation", return_value={"id": _CONVERSATION}):
            scopes = self.read("overview")["timeline"]["retainedScopes"]
        self.assertEqual([item["id"] for item in scopes], ["task", "run:a-last", "run:z-first"])
        for scope in scopes:
            self.assertEqual((scope["hasChanges"], scope["timeKind"], scope["latestAt"]),
                             (False, "run", "1970-01-01T00:00:10Z"))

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
            for item in working["timeline"]["retainedScopes"]:
                self.assertTrue(item["hasChanges"])
                self.assertEqual(item["firstAt"], "1970-01-01T00:00:05Z")
                self.assertEqual(item["latestAt"], item["firstAt"])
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
    def shared_snapshot(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"MODOT_ATLAS_SHARED_CACHE": str(home / "cache")}))
        root = home / "共享项目"
        root.mkdir()
        (root / ".git").mkdir()
        path = "目录/入口..py"
        nodes = [dict(id=str(i), path=path if i < 2 else "other.py", name="符号📍" + str(i),
                      startLine=100 + i, change="added" if i == 1 else "unchanged", orphan=i == 3)
                 for i in range(45)]
        nodes[0]["doc"] = "token sk-1234567890abcdef123456"
        nodes[1]["effects"] = [{"nested": ['},{"nodes":[', "中文\n📍"]}]
        symbols = dict(nodes=nodes, internalEdges=[dict(source="0", target="1", path=path)],
                       externalEdges=[dict(source="1", target="2", sourcePath=path, targetPath="other.py")])
        graph = dict(version=ATLAS_GRAPH_VERSION, overview={"files": [{"path": path}, {"path": "other.py"}]},
                     symbols=symbols)
        store = SharedProjects()
        project = store.publish(root, graph, host="Codex", branch="主线")
        url = "/api/v2/atlas/shared-projects/" + project["id"]

        def read(section, **params):
            query = dict(section=section, revision=project["revision"], **params)
            return workbench.handle("GET", url, {k: [str(v)] for k, v in query.items()}, {}, None)
        return store, root, path, graph, read

    def test_shared_search_and_file_pages_use_saved_rows_without_checkout_or_full_graph(self):
        store, root, path, graph, read = self.shared_snapshot()
        shutil.rmtree(root)
        self.enterContext(patch.object(SharedProjects, "read", side_effect=AssertionError("full graph")))
        self.enterContext(patch.object(workbench, "_ATLAS_PAGE_CHARS", 97))
        for mode, count in [("all", 45), ("orphan", 1), ("changed", 1)]:
            params = {"query": "符号📍"} if mode == "all" else {}
            status, result = read("search", filter=mode, **params)
            self.assertEqual(status, 200)
            self.assertEqual((result["totalMatched"], len(result["results"])), (count, min(40, count)))
            self.assertNotIn("sk-1234567890", str(result))
        self.assertEqual(read("search", query="sk-1234567890")[1]["totalMatched"], 0)
        status, first = read("fileSymbols", path=path)
        self.assertEqual(status, 200)
        self.assertIsNotNone(first["nextOffset"])
        page, chunks = first, [first["chunk"]]
        while page["nextOffset"] is not None:
            status, page = read("fileSymbols", path=path, offset=page["nextOffset"], pageRevision=page["pageRevision"])
            self.assertEqual(status, 200)
            chunks.append(page["chunk"])
        result = json.loads("".join(chunks))
        self.assertEqual(result["nodes"], preview._redact_graph(graph["symbols"]["nodes"][:2]))
        self.assertEqual(result["internalEdges"], graph["symbols"]["internalEdges"])
        self.assertEqual(result["externalEdges"], graph["symbols"]["externalEdges"])
        self.assertEqual([node["id"] for node in result["peerNodes"]], ["2"])
        self.assertEqual(read("fileSymbols", path="unknown.py")[0], 404)
        cursor = dict(offset=first["nextOffset"], pageRevision=first["pageRevision"])
        self.assertEqual(read("fileSymbols", path="other.py", **cursor)[0], 409)
        root.mkdir()
        (root / ".git").mkdir()
        graph["symbols"]["nodes"][0]["name"] = "新版"
        store.publish(root, graph, host="Modot", branch="主线")
        self.assertEqual(read("fileSymbols", path=path, **cursor)[0], 409)
        self.assertEqual(read("search", query="新版")[0], 409)

    def test_shared_search_and_file_cold_reads_share_one_index(self):
        from loop import atlas_shared

        _, _, path, _, read = self.shared_snapshot()
        started, joined, resume = Event(), Event(), Event()
        original = SharedProjects.indexed_rows
        wait_for = atlas_shared.Future.result

        def build(store, project):
            started.set()
            self.assertTrue(resume.wait(10))
            return original(store, project)

        def wait(future):
            joined.set()
            return wait_for(future)

        with (patch.object(SharedProjects, "indexed_rows", autospec=True, side_effect=build) as builds,
              patch.object(atlas_shared.Future, "result", wait), ThreadPoolExecutor(max_workers=2) as pool):
            search = pool.submit(read, "search", query="符号")
            try:
                self.assertTrue(started.wait(5))
                file = pool.submit(read, "fileSymbols", path=path)
                self.assertTrue(joined.wait(5))
                self.assertEqual(read("overview")[0], 200)
            finally:
                resume.set()
            self.assertEqual(search.result()[1]["totalMatched"], 45)
            self.assertEqual(json.loads(file.result()[1]["chunk"])["path"], path)
            self.assertEqual(builds.call_count, 1)

    def test_unbound_library_previews_only_the_selected_checkout_snapshot(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        cache = home / "atlas-cache"
        self.enterContext(patch.dict("os.environ", {"MODOT_ATLAS_SHARED_CACHE": str(cache)}))
        self.enterContext(patch.object(preview.native_atlas, "authority", side_effect=AssertionError("No bound session")))
        store = SharedProjects(cache)
        first, second = home / "main", home / "second"
        first.mkdir()
        (first / ".git").mkdir()
        second.mkdir()
        (second / ".git").mkdir()
        for checkout, host in ((first, "Codex"), (second, "Antigravity")):
            store.publish(checkout, {
                "version": ATLAS_GRAPH_VERSION, "scope": {},
                "overview": {"files": [{"path": f"{checkout.name}.py"}], "impact": {"changedFileCount": 0}},
                "symbols": {"nodes": [], "edges": []},
            }, host=host, branch="main")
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
        shutil.rmtree(second)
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

    def test_shared_overview_redaction_matches_leaks_redact_source_on_multiline_tab_and_unicode(self):
        """A7 回归：多行、制表、Unicode 大小写与无分隔符配置凭据在快筛路径下必须与 leaks.redact_source 逐项一致。"""
        from loop import leaks

        samples = [
            "plain text without any credentials",
            "line1\napi_key\n=\n'AbCdEfGh1234567890XyZ'",
            "cfg\tsecret\t:\t\"SuperSecretToken9876543210\"",
            "authToken = 'TokenValue1234567890abcd'",
            "accessToken: \"AccessVal1234567890abcd\"",
            "privateKey = \"PrivVal1234567890abcdef\"",
            "clientSecret = \"ClientVal1234567890abcd\"",
            "\u017fecret = 'LongSUnicodeSecret1234567'",
            "AP\u0130_KEY = 'TurkishDotISecret1234567'",
            "AP\u0131_KEY = 'TurkishDotlessSecret1234'",
            "API_\u212aEY = 'KelvinKUnicodeSecret1234'",
            "header\n-----BEGIN PRIVATE KEY-----\nabcdef1234567890\n-----END PRIVATE KEY-----",
            "token sk-1234567890abcdef123456",
            "aws AKIA1234567890ABCDEF",
            "gh ghp_1234567890abcdefghij123456",
            "slack xoxb-1234567890-abcdef",
            "google AIzaSyA1234567890abcdefghijklmnopqr",
        ]
        payload = {"overview": {"notes": [{"idx": i, "text": text} for i, text in enumerate(samples)]}}
        dumped = json.loads(preview._redact_and_dump_json(payload))
        for i, original in enumerate(samples):
            expected = leaks.redact_source(original)
            actual = dumped["overview"]["notes"][i]["text"]
            self.assertEqual(actual, expected, f"Mismatch on sample #{i}: {original!r}")


    def test_human_run_label_strips_host_tails_and_never_exposes_32hex(self):
        """v1.1.14 收敛回归：保留运行标题优先取用户任务摘要/改动文件，绝不暴露 32 位原始哈希。"""
        hex_run = "5012eece9b34461aacf82dc540d4ddb1"
        self.assertEqual(
            preview._human_run_label(
                hex_run,
                {"task": "修复 Grok 恢复参数互斥\n用日常语言直接回答所问。内部字段留在执行记录。"},
                ["loop/cli_engines.py"],
            ),
            "修复 Grok 恢复参数互斥",
        )
        self.assertEqual(
            preview._human_run_label(hex_run, {"title": hex_run}, ["loop/a.py", "loop/b.py"]),
            "改动 a.py 等 2 个文件",
        )
        fallback = preview._human_run_label(hex_run, {}, [])
        self.assertEqual(fallback, "运行 5012ee")
        self.assertNotIn(hex_run, fallback)


if __name__ == "__main__":
    unittest.main()
