"""Run the generated Codex and Antigravity MCP configurations over stdio."""

import json
import os
from pathlib import Path
from shutil import which
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
GIT = os.environ.get("HARNESS_GIT") or which("git")


@unittest.skipUnless(GIT, "requires local Git")
class AtlasPluginExportTests(unittest.TestCase):
    def test_generated_antigravity_reads_codex_shared_graph_without_binding(self):
        lab = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="modot-atlas-export-")))
        project, cache = lab / "project", lab / "cache"
        project.mkdir()
        (project / "app.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
        subprocess.run([GIT, "init"], cwd=project, check=True, capture_output=True)

        def stage(host, *scope):
            out = lab / host
            script = ROOT / "atlas-mcp" / "plugins" / host / "stage.py"
            run = subprocess.run(
                [sys.executable, "-I", "-B", str(script), "--source", str(ROOT),
                 "--python", sys.executable, "--cache", str(cache), "--out", str(out),
                 "--git", GIT, "--max-files", "24", "--max-file-bytes", "4096", *scope],
                cwd=lab, capture_output=True, text=True, encoding="utf-8", timeout=25,
            )
            self.assertEqual(0, run.returncode, run.stderr)
            return out

        def run_tools(manifest, name, *calls):
            config = json.loads(manifest.read_text(encoding="utf-8"))["mcpServers"][name]
            args = [arg.replace("${PLUGIN_ROOT}", manifest.parent.as_posix()) for arg in config["args"]]
            requests = [
                {"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                 "params": {"name": tool, "arguments": arguments}}
                for id_, (tool, arguments) in enumerate(calls, 1)
            ]
            run = subprocess.run(
                [config["command"], *args], cwd=lab,
                input="".join(json.dumps(request) + "\n" for request in requests),
                capture_output=True, text=True, encoding="utf-8", timeout=25,
            )
            self.assertEqual(0, run.returncode, run.stderr)
            replies = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(list(range(1, len(calls) + 1)), [reply["id"] for reply in replies])
            results = []
            for reply in replies:
                self.assertIn("result", reply, reply)
                result = reply["result"]
                self.assertFalse(result["isError"], result)
                results.append(result["structuredContent"])
            return results

        codex = stage("codex", "--project", str(project)) / "plugins" / "modot-atlas"
        agy = stage("antigravity")
        bundled_core = agy / "source" / "atlas-core" / "atlas_core"
        self.assertEqual(
            (ROOT / "atlas-core" / "atlas_core" / "shared_projects.py").read_bytes(),
            (bundled_core / "shared_projects.py").read_bytes(),
        )
        codex_manifest = json.loads(
            (codex / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"),
        )
        agy_manifest = json.loads((agy / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(("modot-atlas", "0.3.1"), (codex_manifest["name"], codex_manifest["version"]))
        self.assertEqual(("modot-atlas-graph", "0.3.1"), (agy_manifest["name"], agy_manifest["version"]))
        opened, note = run_tools(
            codex / ".mcp.json", "modot_atlas_app",
            ("atlas_show_graph", {}),
            ("atlas_annotate", {"runId": "atlas-project", "annotations": [
                {"targetType": "file", "target": "app.py", "summary": "返回问候语"},
            ]}),
        )
        entry = note["sharedProject"]
        self.assertEqual(opened["sharedProject"]["id"], entry["id"])
        self.assertNotEqual(opened["sharedProject"]["revision"], entry["revision"])

        listing, preview, page = run_tools(
            agy / "mcp_config.json", "atlas",
            ("atlas_list_shared_projects", {}),
            ("atlas_open_shared_project", {"projectId": entry["id"]}),
            ("atlas_read_shared_project_page", {
                "projectId": entry["id"], "revision": entry["revision"], "section": "overview", "offset": 0,
            }),
        )
        self.assertEqual([entry], listing["projects"])
        self.assertEqual(entry, preview)
        self.assertEqual(str(project), preview["path"])
        self.assertEqual("返回问候语", json.loads(page["chunk"])["files"][0]["summary"])
        self.assertFalse((cache / "worktree-bindings").exists())


if __name__ == "__main__":
    unittest.main()
