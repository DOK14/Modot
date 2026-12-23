"""Dual-mode repository import tests: git clone parsing, custom destinationDir, GitHub MCP discovery & OAuth private fetch."""
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

from loop import (
    contain,
    plugin_connections,
    plugins,
    project_workroom,
    projects,
    repository_import as R,
    safe_executor,
    work_folders,
    workbench as W,
)
from tools.test_conversations import ConversationFixture


class GitCommandParsingTests(unittest.TestCase):
    def test_parses_bare_https_ssh_and_full_git_clone_commands(self):
        h = R.parse_git_source("https://github.com/octocat/Hello-World.git")
        self.assertEqual((h["mode"], h["private"], h["suggestedName"]), ("https", False, "Hello-World"))

        s = R.parse_git_source("git@git.code.tencent.com:team/sub/my-app.git")
        self.assertEqual((s["mode"], s["private"], s["suggestedName"]), ("ssh", True, "my-app"))

        c1 = R.parse_git_source("git clone -b dev --depth 1 --single-branch https://github.com/octocat/Hello-World.git custom-dir")
        self.assertEqual(c1["url"], "https://github.com/octocat/Hello-World.git")
        self.assertEqual(c1["mode"], "https")
        self.assertEqual(c1["explicitName"], "custom-dir")
        self.assertEqual(c1["branchHint"], "dev")

        c2 = R.parse_git_source('git clone --recursive "git@github.com:org/private-repo.git" "local-name"')
        self.assertEqual(c2["url"], "git@github.com:org/private-repo.git")
        self.assertTrue(c2["private"])
        self.assertEqual(c2["explicitName"], "local-name")

    def test_rejects_shell_metacharacters_and_unsafe_git_clone_flags(self):
        unsafe_inputs = (
            "git clone https://github.com/a/b.git; calc.exe",
            "git clone https://github.com/a/b.git | whoami",
            "git clone $(whoami) https://github.com/a/b.git",
            "git clone -c core.sshCommand=evil https://github.com/a/b.git",
            "git clone --upload-pack=evil https://github.com/a/b.git",
            "git clone --config core.fsmonitor=evil https://github.com/a/b.git",
            "git clone --template=/tmp/hooks https://github.com/a/b.git",
            "git clone https://github.com/a/b.git extra1 extra2",
        )
        for bad in unsafe_inputs:
            with self.subTest(bad=bad), self.assertRaises(W.Problem):
                R.parse_git_source(bad)


@unittest.skipUnless(os.name == "nt", "AppContainer import requires Windows")
class DualModeImportTests(ConversationFixture, unittest.TestCase):
    def test_use_default_work_folder_and_one_off_custom_destination_dir(self):
        # 1. Authorizing default work folder via POST /workroom/folders { useDefault: true } creates & authorizes it.
        self.assertIsNone(work_folders.settings()["selectionRevision"])
        code, configured = project_workroom.route("POST", ["folders"], {}, {"useDefault": True})
        self.assertEqual(code, 200)
        self.assertTrue(configured["selectionRevision"])
        self.assertTrue(Path(configured["path"]).is_dir())
        global_root_before = configured["path"]

        # 2. One-off import using explicit destinationDir clones into <custom>/<name> without mutating global work root.
        one_off = self.root / "custom-drop"
        one_off.mkdir()

        def fake_download(destination, stage, profile, check):
            check()
            checkout = stage / "checkout"
            checkout.mkdir()
            (checkout / "README.md").write_text("ok\n", encoding="utf-8")
            return checkout, "a" * 40, "main"

        with patch.object(R, "_download", side_effect=fake_download), \
                patch.object(contain, "ensure_profile", return_value={"ok": True}), \
                patch.object(safe_executor, "_delete_profile"):
            code, started = R.route("POST", [], {
                "url": "git clone https://github.com/octocat/Hello-World.git my-custom-name",
                "confirm": True,
                "destinationDir": str(one_off),
            })
            self.assertEqual(code, 202, started)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                _, status_row = R.route("GET", [started["id"]], {})
                if status_row["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(status_row["state"], "completed", status_row)
        self.assertEqual(Path(status_row["destination"]), one_off / "my-custom-name")
        self.assertTrue((one_off / "my-custom-name" / "README.md").is_file())
        # Global work root remained completely untouched!
        self.assertEqual(work_folders.settings()["path"], global_root_before)

    def test_github_sources_lists_authorized_repos_and_flags_already_imported_projects(self):
        # Without GitHub plugin connected, returns connected=False cleanly.
        with patch.object(plugins, "state", return_value={"plugins": {}}):
            res = R.github_sources({})
            self.assertFalse(res["connected"])
            self.assertEqual(res["repositories"], [])

        # Register a local Git project whose origin points to `octocat/Modot`.
        local_repo = self.root / "Modot"
        local_repo.mkdir()
        ws = {"path": str(local_repo)}
        W.git(ws, ["init", "-b", "main"])
        W.git(ws, ["remote", "add", "origin", "https://github.com/octocat/Modot.git"])
        (local_repo / "a.txt").write_text("hi\n", encoding="utf-8")
        W.git(ws, ["add", "."])
        W.git(ws, ["-c", "user.name=T", "-c", "user.email=t@e.invalid", "commit", "-m", "init"])
        proj = projects.route("POST", ["projects"], {"path": str(local_repo), "confirm": True})[1]

        fake_plugin = {
            "id": "p" * 32,
            "name": "github-mcp",
            "revision": 3,
            "installedAt": 100.0,
            "removed": False,
            "servers": [{"name": "github", "supported": True, "url": plugin_connections.GITHUB_RESOURCE}],
            "connections": {"github": {"method": "github-device"}},
        }

        def fake_github_access(pid, server, op, query):
            if op == "github-account":
                return {
                    "login": "octocat",
                    "installUrl": "https://github.com/apps/modot-l/installations/new",
                    "installations": [{"id": 99, "owner": "octocat", "manageUrl": "https://github.com/settings/installations/99"}],
                }
            return {
                "installationId": 99,
                "repositories": [
                    {"fullName": "octocat/Modot", "private": False},
                    {"fullName": "octocat/secret-app", "private": True},
                ],
                "nextPage": None,
            }

        with patch.object(plugins, "state", return_value={"plugins": {fake_plugin["id"]: fake_plugin}}), \
                patch.object(plugin_connections, "github_access", side_effect=fake_github_access):
            code, res = R.route("GET", ["github-sources"], {}, {})
        self.assertEqual(code, 200)
        self.assertTrue(res["connected"])
        self.assertEqual(res["login"], "octocat")
        by_name = {r["fullName"]: r for r in res["repositories"]}
        self.assertEqual(by_name["octocat/Modot"]["importedProjectId"], proj["id"])
        self.assertIsNone(by_name["octocat/secret-app"]["importedProjectId"])
        self.assertTrue(by_name["octocat/secret-app"]["private"])

    def test_private_github_source_uses_oauth_bundle_isolation(self):
        dest_parent = self.root / "gh-drop"
        dest_parent.mkdir()
        dest = R.Destination(
            None,
            None,
            destination_dir=str(dest_parent),
            github_source={
                "pluginId": "p" * 32,
                "server": "github",
                "repository": "octocat/secret-app",
                "private": True,
            },
        )
        self.assertEqual(dest.url, "https://github.com/octocat/secret-app.git")
        self.assertEqual(dest.github_auth_source, ("p" * 32, "github", "octocat/secret-app"))
        self.assertEqual(dest.target, dest_parent / "secret-app")

        def fake_download(destination, stage, profile, check):
            self.assertEqual(destination.github_auth_source, ("p" * 32, "github", "octocat/secret-app"))
            checkout = stage / "checkout"
            checkout.mkdir()
            (checkout / "main.py").write_text("print(1)\n", encoding="utf-8")
            return checkout, "b" * 40, "main"

        with patch.object(R, "_download", side_effect=fake_download), \
                patch.object(contain, "ensure_profile", return_value={"ok": True}), \
                patch.object(safe_executor, "_delete_profile"):
            code, started = R.route("POST", [], {
                "confirm": True,
                "destinationDir": str(dest_parent),
                "githubSource": {
                    "pluginId": "p" * 32,
                    "server": "github",
                    "repository": "octocat/secret-app",
                    "private": True,
                },
            })
            self.assertEqual(code, 202, started)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                _, status_row = R.route("GET", [started["id"]], {})
                if status_row["state"] != "running":
                    break
                time.sleep(0.05)
        self.assertEqual(status_row["state"], "completed", status_row)
        self.assertEqual(status_row["isolation"], "github-oauth-appcontainer-checkout")
        self.assertTrue((dest_parent / "secret-app" / "main.py").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
