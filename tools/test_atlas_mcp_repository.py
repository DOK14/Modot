"""Repository-level timeline through each MCP host's existing worktree picker."""

import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "atlas-core"), str(ROOT / "atlas-mcp")]

from atlas_core.engine import AtlasEngine, ScanLimits
from atlas_mcp import ServiceError
from atlas_mcp.app import AtlasApp
from atlas_mcp.catalog import GitWorktrees, selected_worktree
from atlas_mcp.protocol import Protocol
from atlas_mcp.session import AtlasSessions

GIT = os.environ.get("HARNESS_GIT") or which("git")


@unittest.skipUnless(GIT, "requires local Git")
class RepositoryTurnTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="atlas-mcp-repo-"))).resolve()
        self.cache = temp / "cache"
        self.a, self.b, self.unused = temp / "A", temp / "B", temp / "unused"
        self.a.mkdir()

        def git(*args):
            subprocess.run([GIT, "-C", str(self.a), *args], check=True, capture_output=True)

        git("init", "--initial-branch=master")
        self.edit(self.a, "ORIGINAL")
        git("add", "app.py")
        git("-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "-m", "Start")
        for directory in (self.b, self.unused):
            git("worktree", "add", "-b", directory.name, str(directory))
        self.choices = GitWorktrees(GIT).list(self.a, include_dates=False)
        self.ids = {Path(t["path"]): t["id"] for t in self.choices}
        self.catalog = Mock()
        self.catalog.list_worktrees.return_value = {"worktrees": self.choices}
        self.catalog.resolve_worktree.side_effect = lambda thread, tree: selected_worktree(self.choices, tree)

    @staticmethod
    def edit(root, text):
        (root / "app.py").write_bytes(f'def read():\n    return "{text}"\n'.encode())

    def start(self, host, *, fixed=False):
        def engine(root):
            return AtlasEngine(root, self.cache, ScanLimits(max_file_bytes=262144, max_files=100))

        sessions = AtlasSessions(
            engine, git=GIT, project=self.a if fixed else None,
            bindings=self.cache / "worktree-bindings" if host == "antigravity" else None,
        )
        sessions.launch_directory = self.a
        self.addCleanup(sessions.close)
        app = AtlasApp(sessions, ROOT / "atlas-ui", host, **{host + "_catalog": self.catalog})
        self.protocol = Protocol(app)

    def call(self, name, arguments):
        reply = self.protocol.dispatch({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments},
        })
        self.assertIn("result", reply, reply)
        result = reply["result"]
        if result["isError"]:
            raise ServiceError(result["content"][0]["text"])
        return result["structuredContent"]

    def open(self, root):
        return self.call("atlas_open_worktree", {"threadId": "chat", "worktreeId": self.ids[root]})["runId"]

    def page(self, view, section, **extra):
        result = self.call("atlas_read_graph_page", {
            "runId": view["runId"], "revision": view["revision"], "section": section, "offset": 0, **extra,
        })
        return json.loads(result["chunk"])

    def choose(self, run, scope):
        return self.call("atlas_select_scope", {"runId": run, "scope": scope})

    def record(self, root):
        run = self.open(root)
        self.edit(root, "RECORDED_" + root.name)
        return self.call("atlas_record_turn", {"runId": run, "kind": "fix", "title": "Update " + root.name})

    def check_removed_source(self, host):
        self.start(host)
        origin = self.open(self.a)
        run = self.open(self.b)
        (self.b / "app.py").write_text('def keep():\n    return "AFTER"\n', encoding="utf-8")
        removal = self.call("atlas_record_turn", {"runId": run, "title": "Remove read", "kind": "fix"})
        # The file now contains a newer function with the same name.
        self.edit(self.b, "LATER")
        local = self.choose(run, "turn:" + removal["turnId"])
        other = self.page(self.call("atlas_read_graph", {"runId": origin}), "timeline")
        entry = next(row for row in other["repositoryTurns"] if row["id"] == removal["turnId"])
        for view in (local, self.choose(origin, entry["scopeId"])):
            with self.subTest(scope=view["runId"]):
                diff = self.page(view, "symbolDiff", symbolId="app.py#read")
                self.assertIn('-    return "ORIGINAL"', diff["text"])
                source = self.page(view, "source", symbolId="app.py#read")
                self.assertEqual('def read():\n    return "ORIGINAL"', source["text"])
                self.assertEqual((1, 2), (source["startLine"], source["endLine"]))
                self.assertTrue(source["historical"])
                self.assertIn("AFTER", self.page(view, "source", symbolId="app.py#keep")["text"])
                with self.assertRaises(ServiceError):
                    self.page(view, "source", symbolId="app.py#never_defined")

    def test_codex_removed_symbol_shows_source_before_removal(self):
        self.check_removed_source("codex")

    def test_antigravity_removed_symbol_shows_source_before_removal(self):
        self.check_removed_source("antigravity")

    def check_host(self, host):
        self.start(host)
        a = self.record(self.a)
        self.assertEqual(["Update A"], [r["title"] for r in self.page(a, "timeline")["repositoryTurns"]])
        b = self.record(self.b)
        self.edit(self.b, "NEWER_UNRECORDED")
        origin = a["runId"]
        rows = self.page(a, "timeline")["repositoryTurns"]
        self.assertEqual({"A", "B"}, {row["checkout"] for row in rows})
        self.assertFalse((self.cache / self.ids[self.unused]).exists())
        other, = [row for row in rows if not row["current"]]
        self.assertEqual(b["turnId"], other["id"])
        scope = other["scopeId"]
        self.assertRegex(scope, "^repo:[a-f0-9]{64}:")
        with self.assertRaises(ServiceError):
            self.choose(origin, scope.rsplit(":", 1)[0] + ":" + a["turnId"])
        bindings = self.cache / "worktree-bindings"
        before = {p.name: p.read_bytes() for p in bindings.glob("*.json")}
        view = self.choose(origin, scope)
        self.assertNotIn(view["runId"], {origin, b["runId"]})
        meta = self.call("atlas_read_graph", {"runId": view["runId"]})
        self.assertEqual(str(self.b), meta["worktreePath"])
        self.assertEqual(scope, meta["activeScope"])
        self.assertEqual(origin, meta["comparison"]["originalRunId"])
        self.assertEqual("repositoryTurn", meta["comparison"]["kind"])
        self.assertEqual(scope, self.page(view, "overview")["turn"]["scopeId"])
        tl = self.page(view, "timeline")
        self.assertEqual(scope, tl["activeScope"])
        self.assertEqual(rows, tl["repositoryTurns"])
        self.assertEqual(a["turnId"], tl["batches"][0]["turns"][0]["id"])
        symbol = {"symbolId": "app.py#read"}
        self.assertIn("RECORDED_B", self.page(view, "source", **symbol)["text"])
        for section, args in (("diff", {"path": "app.py"}), ("symbolDiff", symbol)):
            diff = self.page(view, section, **args)["text"]
            self.assertIn("ORIGINAL", diff)
            self.assertIn("RECORDED_B", diff)
            self.assertNotIn("NEWER_UNRECORDED", diff)
        for name, args in (
            ("atlas_record_turn", {"title": "no", "kind": "fix"}),
            ("atlas_annotate", {"annotations": []}), ("atlas_pin_baseline", {}),
            ("atlas_pin_baseline", {"projectPath": "."}),
        ):
            with self.assertRaises(ServiceError):
                self.call(name, {"runId": view["runId"], **args})
        self.assertEqual(before, {p.name: p.read_bytes() for p in bindings.glob("*.json")})
        for active in (a, b):
            self.assertEqual(active["revision"], self.call("atlas_read_graph", {"runId": active["runId"]})["revision"])
        refreshed = self.choose(meta["comparison"]["originalRunId"], meta["comparison"]["scopeId"])
        self.assertEqual(view["runId"], refreshed["runId"])
        self.assertIn("RECORDED_B", self.page(refreshed, "source", **symbol)["text"])
        with self.assertRaises(ServiceError):
            self.page(view, "source", **symbol)
        back = self.choose(meta["comparison"]["originalRunId"], "working")
        self.assertEqual(origin, back["runId"])
        self.assertIn("RECORDED_A", self.page(back, "source", **symbol)["text"])

    def test_codex_read_only_detour(self):
        self.check_host("codex")

    def test_antigravity_read_only_detour(self):
        self.check_host("antigravity")

    def test_codex_thread_uses_the_current_repository_without_changing_checkout(self):
        self.start("codex")
        self.record(self.b)
        a = self.call("atlas_thread", {})
        other, = self.page(a, "timeline")["repositoryTurns"]
        view = self.choose(a["runId"], other["scopeId"])
        self.assertIn("RECORDED_B", self.page(view, "source", symbolId="app.py#read")["text"])
        self.assertEqual(a["runId"], self.call("atlas_thread", {})["runId"])

    def test_workspace_with_multiple_repositories_never_mixes_their_turns(self):
        self.start("antigravity")
        separate = self.a.parent / "unrelated"
        subprocess.run([GIT, "init", "--initial-branch=master", str(separate)], check=True, capture_output=True)
        added, = GitWorktrees(GIT).list(separate, include_dates=False)
        self.choices.append(added)
        self.ids[separate] = added["id"]
        self.record(separate)
        self.record(self.b)
        a = self.call("atlas_read_graph", {"runId": self.open(self.a)})
        only, = self.page(a, "timeline")["repositoryTurns"]
        self.assertEqual("Update B", only["title"])

    def test_opening_a_second_turn_cannot_retarget_an_in_flight_read_graph(self):
        self.start("codex")
        self.record(self.b)
        self.record(self.unused)
        a = self.call("atlas_read_graph", {"runId": self.open(self.a)})
        first, next_turn = self.page(a, "timeline")["repositoryTurns"]
        older = self.choose(a["runId"], first["scopeId"])
        latest = self.choose(a["runId"], next_turn["scopeId"])
        self.assertNotEqual(older["runId"], latest["runId"])
        with self.assertRaises(ServiceError):
            self.call("atlas_read_graph", {"runId": older["runId"]})
        self.assertEqual(next_turn["scopeId"], self.page(latest, "overview")["turn"]["scopeId"])

    def test_hidden_worktree_and_fixed_project_cannot_reuse_an_old_entry(self):
        self.start("antigravity")
        self.record(self.b)
        run = self.open(self.a)
        a = self.call("atlas_read_graph", {"runId": run})
        other, = self.page(a, "timeline")["repositoryTurns"]
        self.choices[:] = [row for row in self.choices if Path(row["path"]) != self.b]
        self.assertEqual([], self.page(a, "timeline")["repositoryTurns"])
        master = self.call("atlas_compare_master", {"runId": run, "revision": a["revision"]})
        self.assertEqual([], self.page(master, "timeline")["repositoryTurns"])
        with self.assertRaises(ServiceError):
            self.choose(run, other["scopeId"])
        self.start("codex", fixed=True)
        fixed = self.call("atlas_show_graph", {})
        self.assertEqual([], self.page(fixed, "timeline")["repositoryTurns"])
        with self.assertRaises(ServiceError):
            self.choose(fixed["runId"], other["scopeId"])


if __name__ == "__main__":
    unittest.main()
