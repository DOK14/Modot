"""Exercise the same Atlas deltas, shared first graph and native paging used by the canvas."""

import json
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "atlas-core"), str(ROOT / "atlas-mcp")]

from atlas_core.engine import AtlasEngine, ScanLimits
from atlas_core.graph import build_graph
from atlas_core.shared_projects import SharedProjects
from atlas_core.turns import TurnLedger, merge_turn_bundle, repository_turns, resolve_repository_turn
from atlas_mcp.session import AtlasSessions
from loop import native_atlas_preview as preview


class AtlasChangeMapTests(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="atlas-map-")))
        self.root, self.cache = work / "project", work / "cache"
        self.root.mkdir()
        self.engine = AtlasEngine(self.root, self.cache, ScanLimits(max_file_bytes=262144, max_files=100))

    def snap(self, files):
        return self.engine.snapshot_sources({p: text.encode("utf-8") for p, text in files.items()})

    def test_same_folder_names_get_distinct_short_labels_and_duplicate_sources_appear_once(self):
        common = self.root / ".git"
        ledgers = []
        for name in ("A", "B"):
            tree = self.root.parent / name / "my-agent"
            tree.mkdir(parents=True)
            gd = common / "worktrees" / name
            gd.mkdir(parents=True)
            (gd / "commondir").write_text("../..", encoding="utf-8")
            (tree / ".git").write_text(f"gitdir: {gd}", encoding="utf-8")
            ledger = TurnLedger(tree, self.cache)
            ledger.record_turn(base_snapshot=self.snap({}), head_snapshot=self.snap({"a.py": "x=1"}),
                               title="同一标题", kind="fix", head_blobs={"a.py": b"x=1"})
            ledgers.append(ledger)
        a, b = ledgers
        sources = [("local", a, ""), ("other", b, ""), ("repeat", b, "")]
        rows = repository_turns(a, sources)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["checkout"] for r in rows}, {"A/my-agent", "B/my-agent"})
        other = next(r for r in rows if not r["current"])
        self.assertEqual(resolve_repository_turn(a, sources, other["scopeId"]), ("other", b, other["id"]))
        self.assertNotIn(str(self.root.parent), json.dumps(rows))

    def swap(self):
        files = {"old.py": "def former(): return 1\n", "new.py": "def current(): return 2\n"}
        files["app.py"] = "from old import former\ndef run(): return former()\ndef stay(): return 3\n"
        before = self.snap(files)
        files["app.py"] = "from new import current\n\ndef run(): return current()\ndef stay(): return 3\n"
        return build_graph(before, self.snap(files))

    def test_swapped_calls_keep_removed_imports_separate_from_calls(self):
        overview = self.swap()["overview"]
        changes = overview["changeMap"]
        self.assertTrue(changes["available"])
        nodes = {n["id"]: n for n in changes["nodes"]}
        self.assertEqual("module", nodes["app.py#<module>"]["kind"])
        self.assertEqual("modified", nodes["app.py#run"]["change"])
        self.assertNotIn("app.py#stay", nodes)
        for sid in ("old.py#former", "new.py#current"):
            self.assertEqual("unchanged", nodes[sid]["change"])
        self.assertEqual({
            ("app.py#run", "old.py#former", "call", "removed", 2),
            ("app.py#run", "new.py#current", "call", "added", 3),
            ("app.py#<module>", "old.py#former", "import", "removed", 1),
            ("app.py#<module>", "new.py#current", "import", "added", 1),
        }, {(e["source"], e["target"], e["kind"], e["change"], e["line"]) for e in changes["edges"]})
        # No call to former survives in the architecture. Its definition did not change.
        self.assertEqual(["new.py"], [r["to"] for r in overview["fileEdges"]])
        self.assertEqual(["old.py#former"], [r["symbolId"] for r in changes["risks"]])

    def test_function_body_only_and_moved_call_lines(self):
        old = "def helper(): return 1\ndef stay(): return helper()\n"
        new = "def helper():\n    return 7\n\ndef stay(): return helper()\n"
        before, after = self.snap({"file.py": old}), self.snap({"file.py": new})
        changes = build_graph(before, after)["overview"]["changeMap"]
        self.assertEqual([("helper", "modified")], [(n["name"], n["change"]) for n in changes["nodes"]])
        self.assertEqual([], changes["edges"])
        self.assertEqual([], changes["risks"])

    def test_repeated_calls_in_same_file_count_changed_call_sites(self):
        source = "def f(): return 1\ndef g(): return f()\n"
        before = self.snap({"file.py": source})
        after = self.snap({"file.py": "def f(): return 1\ndef g():\n    f()\n    f()\n    return f()\n"})
        for a, b, change in ((before, after, "added"), (after, before, "removed")):
            delta = build_graph(a, b)["overview"]["changeMap"]
            edge, = delta["edges"]
            self.assertEqual(("file.py#g", "file.py#f", 2, change),
                             (edge["source"], edge["target"], edge["count"], edge["change"]))

    def test_removed_file_uses_before_group_and_original_source(self):
        declarations = {"modules": {"ui": ["ui"], "core": ["core"]}}
        files = {"atlas.boundaries.json": json.dumps(declarations),
                 "ui/page.py": "from core.legacy import run\nrun()\n",
                 "core/legacy.py": "\ndef run(): return 8\n"}
        notes = {"submodules": {"core": [{"id": "core::legacy", "name": "原模块", "paths": ["core/legacy.py"]}]}}
        before = self.snap(files)
        del files["core/legacy.py"]
        files["ui/page.py"] = "value = 0\n"
        after = self.snap(files)
        overview = build_graph(before, after, annotations=notes)["overview"]
        changes = overview["changeMap"]
        removed, = changes["removedFiles"]
        self.assertEqual(("core", "core::legacy", "removed"),
                         (removed["moduleId"], removed["submoduleId"], removed["change"]))
        self.assertNotIn("core/legacy.py", {f["path"] for f in overview["files"]})
        target = next(n for n in changes["nodes"] if n["id"] == "core/legacy.py#run")
        self.assertEqual(("core", "core::legacy", "removed", 2),
                         (target["moduleId"], target["submoduleId"], target["change"], target["startLine"]))
        self.assertTrue(any(e["source"] == "ui/page.py#<module>" and e["change"] == "removed"
                            and e["kind"] == "call" for e in changes["edges"]))

    def test_scope_risk_diff_and_model_evidence(self):
        rules = {"modules": {"ui": ["ui"], "core": ["core"]}, "deny": [{"from": "ui", "to": "core"}]}
        files = {"atlas.boundaries.json": json.dumps(rules),
                 "ui/a.py": "from core.lib import read\ndef a(): return read()\n",
                 "ui/b.py": "def b(): return 4\n",
                 "core/lib.py": "def read(): return 2\n"}
        before = self.snap(files)
        files["ui/a.py"] = "from core.lib import read\ndef a(): return read() + read()\n"
        files["ui/b.py"] = "from core.lib import read\ndef b(): return read()\n"
        after = self.snap(files)
        turn = {"headFiles": after.files, "risks": [
            {"path": "ui/b.py", "symbolId": "ui/b.py#b", "note": "新增读取"},
            {"path": "core/lib.py", "note": "文件没改"},
            {"path": "ui/b.py", "symbolId": "ui/b.py#missing", "note": "无法核对"},
        ]}
        overview = build_graph(before, after, turn_bundle=turn)["overview"]
        current, changes = overview["architectureRisks"], overview["changeMap"]["risks"]
        self.assertEqual({"ui/a.py", "ui/b.py"}, {r["path"] for r in current if r["kind"] == "boundary"})
        self.assertEqual(["ui/b.py"], [r["path"] for r in changes if r["kind"] == "boundary"])
        self.assertEqual(["新增读取"], [r["note"] for r in changes if r["source"] == "ai"])
        turn["headFiles"] = before.files
        stale = build_graph(before, after, turn_bundle=turn)["overview"]["changeMap"]
        self.assertFalse(any(r["source"] == "ai" for r in stale["risks"]))

    def test_missing_baseline_is_not_a_whole_project_addition(self):
        snapshot = self.snap({"api.py": "def call(): return 3\n"})
        for placeholder in (snapshot, self.snap({})):
            overview = build_graph(placeholder, snapshot)["overview"]
            self.assertEqual({"available": False, "nodes": [], "edges": [], "removedFiles": [], "risks": []},
                             overview["changeMap"])
            self.assertTrue(overview["architectureRisks"])
        valid = build_graph(self.snap({}), snapshot, comparison_available=True)["overview"]["changeMap"]
        self.assertTrue(valid["available"])
        self.assertEqual(["added"], [n["change"] for n in valid["nodes"]])

    def test_shared_first_screen_and_native_pages_keep_the_same_delta(self):
        graph = self.swap()
        store = SharedProjects(self.cache)
        # Non-Git directories are excluded from the shared repository library by default.
        self.assertIsNone(store.publish(self.root, graph, host="Modot"))
        (self.root / ".git").mkdir(exist_ok=True)
        entry = store.publish(self.root, graph, host="Modot")
        self.assertIsNotNone(entry)
        light = store.read_overview(entry["id"])["graph"]
        self.assertNotIn("symbols", light)
        payload = preview._encode(preview._redact_graph(light))
        args, chunks, offset = {}, [], 0
        while offset is not None:
            page = preview._page(payload, entry["revision"], "overview", args, offset, 401)
            args["pageRevision"] = page["pageRevision"]
            chunks.append(page["chunk"])
            offset = page["nextOffset"]
        self.assertGreater(len(chunks), 1)
        overview = json.loads("".join(chunks))["overview"]
        for key in ("changeMap", "architectureRisks"):
            self.assertEqual(graph["overview"][key], overview[key])

    def test_mcp_record_turn_forwards_the_comparison_to_the_first_page(self):
        path = self.root / "entry.py"
        path.write_text("def before(): return 1\ndef run(): return before()\n", encoding="utf-8")
        sessions = AtlasSessions(lambda r: AtlasEngine(r, self.cache, self.engine.limits), project=self.root)
        self.addCleanup(sessions.close)
        run = sessions.open({})["runId"]
        sessions.pin_baseline({"runId": run})
        path.write_text("def after(): return 1\ndef run(): return after()\n", encoding="utf-8")
        sessions.record_turn({"runId": run, "kind": "behavior", "title": "改用 after"})
        meta = sessions.read_graph(run)
        self.assertTrue(meta["activeScope"].startswith("turn:"))
        page = sessions.read_page(run, meta["revision"], "overview", 0)
        overview = json.loads(page["chunk"])
        self.assertIn("architectureRisks", overview)
        timeline = json.loads(sessions.read_page(run, meta["revision"], "timeline", 0)["chunk"])
        group, = timeline["batches"]
        self.assertEqual(group["firstAt"], group["latestAt"])
        self.assertEqual(group["turns"][0]["createdAt"], overview["turn"]["createdAt"])
        self.assertTrue(overview["turn"]["createdAt"].endswith("Z"))
        self.assertEqual({("added", "entry.py#after"), ("removed", "entry.py#before")},
                         {(e["change"], e["target"]) for e in overview["changeMap"]["edges"]})

    def test_topic_uses_recorded_timestamps_instead_of_snapshot_read_time(self):
        old = self.snap({"item.py": "def f(): return 1\n"})
        new = self.snap({"item.py": "def f(): return 3\n"})
        first = dict(title="修改返回值", kind="behavior", createdAt="2026-12-09T16:55:43Z")
        last = dict(title="再次修改", kind="behavior", createdAt="2026-12-10T01:23:45Z")
        bundle = merge_turn_bundle("topic:timing", [first, last])
        meta = build_graph(old, new, turn_bundle=bundle)["overview"]["turn"]
        self.assertEqual((first["createdAt"], last["createdAt"]), (meta["firstAt"], meta["latestAt"]))
        self.assertNotIn("createdAt", meta)
        single = merge_turn_bundle("turn:timing", [first])
        self.assertEqual(first["createdAt"], build_graph(old, new, turn_bundle=single)["overview"]["turn"]["createdAt"])
        self.assertIsNone(build_graph(old, new)["overview"]["turn"])


if __name__ == "__main__":
    unittest.main()
