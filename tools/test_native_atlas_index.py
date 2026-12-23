"""Exercise native Atlas source and checkout scope through the paged preview."""

import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

from loop import native_atlas as atlas, native_atlas_preview as preview, project_workroom, projects, project_transaction
from loop import workbench as W
from tools import test_agent_code, test_change_ranges, test_project_workroom
from tools.test_conversations import ConversationFixture


class NativeAtlasIndexTests(ConversationFixture, unittest.TestCase):
    setup_project = test_project_workroom.ProjectWorkroomTests.setup_project
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant
    operation = test_change_ranges.RangeTests.operation
    write = test_change_ranges.RangeTests.write

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_INDEX_DIR": str(self.root / "indexes"),
            "MODOT_ATLAS_SHARED_CACHE": str(self.root / "atlas-shared"),
            "GIT_CONFIG_GLOBAL": str(self.root / "no-global-config"),
            "GIT_CONFIG_NOSYSTEM": "1",
        }))

    def grant_scope(self, ident, rid):
        return ident, rid, project_workroom.context(ident)["scopeRevision"]

    def get(self, owner, section, **fields):
        ident, resource, scope_revision = owner
        args = dict(section=section, resourceId=resource, scopeRevision=scope_revision, **fields)
        return preview.get(ident, {key: [value] for key, value in args.items()}, page_chars=4096)

    def document(self, owner, section="overview", **fields):
        page = self.get(owner, section, **fields)
        chunks = [page["chunk"]]
        while page["nextOffset"] is not None:
            page = self.get(owner, section, **fields, offset=str(page["nextOffset"]),
                            pageRevision=page["pageRevision"])
            chunks.append(page["chunk"])
        return json.loads("".join(chunks))

    def snippet(self, owner, view, symbol):
        return self.get(owner, "source", revision=view["revision"], scope=view["activeScope"], symbolId=symbol)

    def files(self, view):
        return {row["path"] for row in view["overview"]["files"]}

    def test_plain_workspace_excludes_private_and_ignored_files_after_refresh(self):
        path, _, resource, thread = self.setup_project()
        source = path / "api.py"
        source.write_text("def entry():\n    return 1\n", encoding="utf-8")
        (path / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
        for name in (".env", "ignored.py", "credentials.json", ".scratch/draft.py"):
            item = path / name
            item.parent.mkdir(exist_ok=True)
            item.write_text("PRIVATE_MARKER", encoding="utf-8")

        owner = self.grant_scope(thread["id"], resource["id"])
        with patch.object(atlas, "_read_source", wraps=atlas._read_source) as reads:
            first = self.document(owner)
            self.assertEqual({call.args[1] for call in reads.call_args_list}, {"api.py"})
        self.assertFalse(first["hasGit"])
        self.assertEqual(self.files(first), {"api.py"})
        self.assertIn("return 1", self.snippet(owner, first, "api.py#entry")["text"])

        source.write_text("def entry():\n    return 2\n", encoding="utf-8")
        with self.assertRaises(W.Problem) as caught:
            self.snippet(owner, first, "api.py#entry")
        self.assertEqual(caught.exception.code, "atlas_changed")
        refreshed = self.document(owner)
        self.assertIn("return 2", self.snippet(owner, refreshed, "api.py#entry")["text"])

        (path / ".gitignore").write_text("ignored.py\napi.py\n", encoding="utf-8")
        with self.assertRaises(W.Problem) as caught:
            self.snippet(owner, refreshed, "api.py#entry")
        self.assertEqual(caught.exception.code, "resource_denied")
        self.assertNotIn("api.py", self.files(self.document(owner)))

    def test_unsupported_language_does_not_show_fabricated_symbols(self):
        path, _, resource, thread = self.setup_project()
        (path / "api.py").unlink()
        (path / "main.rs").write_text("fn main() {}", encoding="utf-8")
        owner = self.grant_scope(thread["id"], resource["id"])
        view = self.document(owner)
        self.assertFalse(view["hasGit"])
        self.assertNotIn("main.rs", self.files(view))
        self.assertEqual(self.document(owner, "symbols", revision=view["revision"])["nodes"], [])

    def test_revocation_during_graph_build_and_moved_path_reject_source(self):
        path, project, resource, thread = self.setup_project()
        (path / "api.py").write_text("def entry():\n    return True\n", encoding="utf-8")
        owner = self.grant_scope(thread["id"], resource["id"])
        first = self.document(owner)
        self.assertIn("return True", self.snippet(owner, first, "api.py#entry")["text"])

        build = preview.build_graph
        permission = ["projects", project["id"], "resources", resource["id"], "permission"]

        def revoke(*args, **kwargs):
            graph = build(*args, **kwargs)
            projects.route("POST", permission, {"permission": "none"})
            return graph

        # 未改动的检出会复用首图。改另一份文件触发真正的重建，保留 api.py 供撤权后回读。
        (path / "added.py").write_text("def added(): return 1\n", encoding="utf-8")
        with patch.object(preview, "build_graph", side_effect=revoke) as rebuilding:
            with self.assertRaises(W.Problem) as caught:
                self.document(owner)
        rebuilding.assert_called_once()
        self.assertEqual(caught.exception.code, "resource_denied")
        with self.assertRaises(W.Problem) as caught:
            self.snippet(owner, first, "api.py#entry")
        self.assertEqual(caught.exception.code, "resource_denied")

        projects.route("POST", permission, {"permission": "read", "confirm": True})
        owner = self.grant_scope(thread["id"], resource["id"])
        path.rename(path.with_name("moved"))
        with self.assertRaises(W.Problem) as caught:
            self.document(owner)
        self.assertEqual(caught.exception.code, "resource_moved")

    def test_git_base_resolves_removed_symbol_in_modified_file(self):
        path = self.setup_code()
        owner = self.grant_scope(self.t["id"], self.r["id"])
        (path / "calc.py").write_text("def replacement():\n    return 2\n", encoding="utf-8")
        view = self.document(owner)
        self.assertTrue(view["hasGit"])
        current = self.document(owner, "fileSymbols", revision=view["revision"], path="calc.py")
        self.assertIn("calc.py#replacement", {item["id"] for item in current["nodes"]})
        original = self.snippet(owner, view, "calc.py#add")
        self.assertTrue(original["historical"])
        self.assertIn("return a-b", original["text"])

    def test_run_and_task_use_retained_bytes_after_live_edits(self):
        self.path = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/atlas-retained"])
        row = self.write("def add(a,b):\n    return a+b\n")
        self.assertEqual(row["state"], "observed")
        (self.path / "calc.py").write_text("def other():\n    return 99\n", encoding="utf-8")
        owner = self.grant_scope(self.t["id"], self.r["id"])
        for scope in ("run:run-a", "task"):
            with self.subTest(scope=scope):
                view = self.document(owner, scope=scope)
                source = self.snippet(owner, view, "calc.py#add")
                self.assertTrue(source["historical"])
                self.assertIn("return a+b", source["text"])
                self.assertNotIn("return 99", source["text"])
        self.grant(permission="none")
        with self.assertRaises(W.Problem) as caught:
            self.document(owner, scope="run:run-a")
        self.assertEqual(caught.exception.code, "resource_denied")

    @unittest.skipUnless(os.name == "nt", "Windows transaction View")
    def test_staged_source_has_exact_bytes_and_does_not_replace_the_live_graph(self):
        path, _, resource, thread = self.setup_project()
        (path / "api.py").write_text("def old():\n    return True\n", encoding="utf-8")
        owner = self.grant_scope(thread["id"], resource["id"])
        stage = project_transaction.View.create(self.root / "stages", path, ["atlas-test"])
        self.addCleanup(stage.discard)
        stage.remove("api.py")
        staged_bytes = b"def candidate():\n    return False\n"
        stage.replace("new.py", staged_bytes)

        self.assertEqual(atlas.read_project_bytes(path, "new.py", project_view=stage), staged_bytes)
        view = self.document(owner)
        self.assertEqual(self.files(view), {"api.py"})
        self.assertIn("return True", self.snippet(owner, view, "api.py#old")["text"])
        self.assertFalse((path / "new.py").exists())

    def test_junction_is_not_walked_and_linked_boundary_fails(self):
        path, _, resource, thread = self.setup_project()
        outside = self.root / "external"
        outside.mkdir()
        (outside / "outside.py").write_text("def outside():\n    return 1\n", encoding="utf-8")
        link = path / "linked"
        if os.name == "nt":
            subprocess.run([shutil.which("cmd.exe"), "/c", "mklink", "/J", str(link), str(outside)],
                           check=True, capture_output=True)
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)
            self.addCleanup(link.unlink)
        owner = self.grant_scope(thread["id"], resource["id"])
        self.assertNotIn("linked/outside.py", self.files(self.document(owner)))
        (path / "atlas.boundaries.json").write_text('{"modules":{"bad":["linked"]}}', encoding="utf-8")
        with self.assertRaises(W.Problem) as caught:
            self.document(owner)
        self.assertEqual(caught.exception.code, "atlas_source_invalid")

    def test_typescript_facts_use_the_trusted_host_compiler_or_report_absence(self):
        path, _, resource, thread = self.setup_project()
        (path / "entry.ts").write_text(
            "export function call(): number { return helper(); }\nfunction helper(): number { return 1; }\n",
            encoding="utf-8")
        owner = self.grant_scope(thread["id"], resource["id"])
        original = atlas._host_runtime()
        with patch.object(atlas, "_host_runtime", return_value=()):
            reduced = self.document(owner)
        self.assertIn("编译器不可用", reduced["notice"])
        self.assertNotIn("entry.ts", self.files(reduced))
        if not original:
            self.skipTest("Host TypeScript compiler not configured for the real compiler case")
        real = self.document(owner)
        self.assertIn("entry.ts", self.files(real))
        symbols = self.document(owner, "symbols", revision=real["revision"])
        self.assertTrue(any(edge["source"] == "entry.ts#call" and edge["target"] == "entry.ts#helper"
                            for edge in symbols["internalEdges"]))
        self.assertNotIn("编译器不可用", real["notice"])


if __name__ == "__main__":
    unittest.main()
