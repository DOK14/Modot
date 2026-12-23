"""Repo import authorization and publication, using only disposable destinations."""

import io
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

from loop import contain, permissions, projects, repository_import as R, repository_staging, safe_executor, work_folders
from loop import workbench as W
from tools.test_conversations import ConversationFixture


class PublicAddressTests(unittest.TestCase):
    def test_sources_have_no_credentials_commands_ports_or_private_addresses(self):
        for raw in ("file:///code/repo", "ssh://github.com/a/b", "https://user@github.com/a/b",
                    "https://github.com:443/a/b", "https://git.local/a/b?token=x",
                    "https://127.0.0.1/a/b", "https://github.com/a/../b", "https://github.com/a/%2e%2e"):
            with self.subTest(raw=raw), self.assertRaises(W.Problem):
                R.source_url(raw)
        self.assertEqual(R.source_url("https://Example.COM/team/sub/repo.git"),
                         ("https://example.com/team/sub/repo.git", "example.com", "repo"))
        with patch.object(socket, "getaddrinfo", return_value=[
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 443)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("8.8.8.8", 443))]):
            with self.assertRaises(W.Problem) as denied:
                R.public_addresses("git.example.com", lambda: None)
            self.assertEqual(denied.exception.code, "repository_address_denied")

    def test_synthetic_dns_is_replaced_only_by_verified_public_addresses(self):
        with patch.object(socket, "getaddrinfo", return_value=[
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.18.0.5", 443))
        ]), patch.object(R, "_public_dns", return_value={ipaddress.ip_address("8.8.8.8")}) as resolve:
            self.assertEqual(R.public_addresses("git.example.com", lambda: None), "8.8.8.8")
        resolve.assert_called_once_with("git.example.com")


@unittest.skipUnless(os.name == "nt", "AppContainer import and no-replace rename require Windows")
class RepositoryImportTests(ConversationFixture, unittest.TestCase):
    url = "https://github.com/octocat/Hello-World.git"

    def selected_folder(self):
        root = self.root / "selected"
        root.mkdir()
        return work_folders.configure(str(root))

    def test_destination_must_be_selected_and_bound_to_the_confirmation(self):
        with self.assertRaises(W.Problem) as denied:
            R.Destination(self.url)
        self.assertEqual(denied.exception.code, "destination_not_authorized")
        selected = self.selected_folder()
        with self.assertRaises(W.Problem) as denied:
            R.route("POST", [], dict(url=self.url, confirm=True, workFolderRevision="stale"))
        self.assertEqual(denied.exception.code, "import_destination_changed")
        self.assertFalse(Path(selected["projects"]).exists())

    def project_chat(self, *, writable=True):
        root = self.root / "Current project"
        root.mkdir()
        owner = projects.open_folder(str(root), True, owned=writable)
        sid = self.call("POST", body={"projectId": owner["id"]})[1]["id"]
        projects.snapshot(sid)
        return root, owner, sid

    def test_chat_import_uses_project_for_https_and_ssh_without_setting_global_folder(self):
        root, owner, sid = self.project_chat()
        unrelated = self.root / "other"
        unrelated.mkdir()
        (root / "existing.txt").write_bytes(b"user")
        def download(destination, stage, profile, check):
            check()
            checkout = stage / "checkout"
            checkout.mkdir()
            (checkout / "README.md").write_bytes(b"imported")
            return checkout, "a" * 40, "main"

        def approve(action, *, human_only, validate_live):
            self.assertTrue(human_only)
            self.assertEqual(Path(action["destination"]).parent, root)
            self.assertFalse(Path(action["destination"]).exists())
            validate_live()

        with patch("loop.tools.current_call", return_value=dict(sessionId=sid, nativeExecutor=True, role="executor")), \
                patch.object(permissions, "authorize", side_effect=approve) as approvals, \
                patch.object(R, "_download", side_effect=download), \
                patch.object(contain, "ensure_profile", return_value={"ok": True}), patch.object(safe_executor, "_delete_profile"):
            for tool, url, name in ((R.private_tool, "git@fixture.example:team/one.git", "one"),
                                    (R.tool, "https://fixture.example/team/two.git", "two")):
                receipt = tool(url)
                self.assertTrue(receipt["ok"], receipt)
                self.assertEqual(receipt["projectId"], owner["id"])
                self.assertEqual(receipt["resourceId"], owner["folderResourceId"])
                self.assertEqual(Path(receipt["destination"]), root / name)
                self.assertEqual((root / name / "README.md").read_bytes(), b"imported")
                from loop.project_workroom import context
                self.assertEqual(context(sid)["importLocation"], {"resourceId":owner["folderResourceId"],"directory":name})
                self.assertEqual(tool(url)["code"], "import_destination_exists")
                if name == "one":
                    self.assertIsNone(work_folders.settings()["selectionRevision"])
                    work_folders.configure(str(unrelated))
        self.assertEqual(approvals.call_count, 2)
        self.assertEqual(set(W.registry()["projects"]), {owner["id"]})
        self.assertFalse((unrelated / "projects").exists())
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["existing.txt", "one", "two"])
        self.assertEqual((root / "existing.txt").read_bytes(), b"user")

    def test_ordinary_chat_import_binds_the_original_thread_without_replacing_frozen_grants(self):
        self.selected_folder()
        sid = self.call("POST")[1]["id"]
        other = self.call("POST")[1]["id"]
        captured = projects.snapshot(sid)
        def download(destination, stage, profile, check):
            check()
            checkout = stage / "checkout"
            checkout.mkdir()
            (checkout / "README.md").write_text("imported", encoding="utf8")
            return checkout, "abc", "main"
        with patch("loop.tools.current_call", return_value=dict(sessionId=sid, nativeExecutor=True, role="executor")), \
                patch.object(permissions, "authorize"), patch.object(R,"_download",side_effect=download), \
                patch.object(contain, "ensure_profile", return_value={"ok": True}), patch.object(safe_executor,"_delete_profile"):
            receipt = R.tool(self.url)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(projects.conversation(sid)["projectId"], receipt["projectId"])
        self.assertEqual(projects.scope(sid)["lastRun"], captured)
        self.assertEqual(projects.snapshot(sid)["resources"][0]["id"], receipt["resourceId"])
        self.assertIsNone(projects.conversation(other).get("projectId"))

    def test_project_without_run_write_grant_does_not_fall_back_and_revocation_stops_publication(self):
        root, owner, sid = self.project_chat(writable=False)
        self.selected_folder()
        url = "git@fixture.example:team/sample.git"
        def select_checkout(selected):
            status, result = self.call("POST", "/" + sid + "/scope", {
                "projectId": owner["id"],
                "resourceIds": [owner["folderResourceId"]] if selected else [],
            })
            self.assertEqual(status, 200, result)

        select_checkout(False)
        projects.snapshot(sid)

        def revoke(action, *, human_only, validate_live):
            select_checkout(False)
            validate_live()
        with patch("loop.tools.current_call", return_value=dict(sessionId=sid, nativeExecutor=True, role="executor")), \
                patch.object(permissions, "authorize", side_effect=revoke) as approvals, patch.object(R, "_download") as download:
            self.assertEqual(R.private_tool(url).get("code"), "project_import_permission")
            select_checkout(True)
            self.assertEqual(R.private_tool(url).get("code"), "project_import_permission")
            approvals.assert_not_called()
            projects.snapshot(sid)
            self.assertEqual(R.private_tool(url).get("code"), "project_import_permission")
            approvals.assert_called_once()
            download.assert_not_called()
        self.assertEqual(list(root.iterdir()), [])

    def test_project_destination_follows_active_checkout_and_cannot_move_after_approval(self):
        root, owner, sid = self.project_chat()
        other = self.root / "worktree"
        other.mkdir()
        folder = owner["folderResourceId"]
        binding = dict(id="test-checkout", projectId=owner["id"], sourcePath=str(root), path=str(other),
                       used=True, active=True)
        old = R.Destination(self.url, session_id=sid, project_id=owner["id"])
        W.change_registry(lambda data: data["threads"][sid].update(codeWorktrees={folder: binding}))
        with self.assertRaises(W.Problem):
            old.check()
        projects.snapshot(sid)
        current = R.Destination(self.url, session_id=sid, project_id=owner["id"])
        self.assertEqual(current.target, other / "Hello-World")
        self.assertEqual(current.resource_id, binding["id"])

        def switch_before_publication(destination, stage, profile, check):
            checkout = stage / "checkout"
            checkout.mkdir()
            projects.set_scope(sid, dict(projectId=None, resourceIds=[]), self.sv)
            return checkout, "b" * 40, "main"
        with patch.object(R, "_download", side_effect=switch_before_publication), \
                patch.object(contain, "ensure_profile", return_value={"ok":True}), patch.object(safe_executor, "_delete_profile"), \
                self.assertRaises(W.Problem):
            R.import_project(current, lambda: False, permissions.profile()["revision"])
        self.assertEqual(list(root.iterdir()), [])
        self.assertEqual(list(other.iterdir()), [])

    def test_authorized_project_subdirectory_under_an_outer_checkout_is_the_destination(self):
        root, owner, sid = self.project_chat()
        (root.parent / ".git").mkdir()
        destination = R.Destination(self.url, session_id=sid, project_id=owner["id"])
        destination.check()
        self.assertEqual(destination.target.parent, root)

    def test_restart_reclaims_only_the_recorded_stage_in_the_project(self):
        root, owner, _ = self.project_chat()
        script = ("import sys; from pathlib import Path; from loop import repository_staging; "
                  "print(repository_staging.create(Path(sys.argv[1]), project_id=sys.argv[2]).path.name)")
        child = subprocess.run([sys.executable, "-B", "-c", script, str(root), owner["id"]],
                               env=dict(os.environ, HARNESS_DATA=str(self.root)), capture_output=True,
                               check=True, text=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
        abandoned = root / child.stdout.strip()
        (abandoned / "partial.pack").write_bytes(b"partial download")
        keep = root / ".modot-import-000000000000"
        keep.mkdir()
        (keep / "note").write_bytes(b"keep")
        repository_staging.recover()
        self.assertFalse(abandoned.exists())
        self.assertEqual((keep / "note").read_bytes(), b"keep")

    def test_directory_created_during_download_is_preserved(self):
        self.selected_folder()
        destination = R.Destination(self.url)
        original_projects = W.registry().get("projects", {})

        def competing_checkout(target, stage, _, check):
            checkout = stage / "checkout"
            checkout.mkdir()
            (checkout / "README").write_text("downloaded")
            target.target.mkdir()
            (target.target / "keep.txt").write_bytes(b"user owned")
            return checkout, "a" * 40, "master"

        with patch.object(R, "_download", side_effect=competing_checkout), \
             patch.object(contain, "ensure_profile", return_value={"ok": True}), \
             patch.object(safe_executor, "_delete_profile"):
            with self.assertRaises(W.Problem) as denied:
                R.import_project(destination, lambda: False, permissions.profile()["revision"])
        self.assertEqual(denied.exception.code, "import_destination_exists")
        self.assertEqual((destination.target / "keep.txt").read_bytes(), b"user owned")
        self.assertFalse((destination.target / "README").exists())
        self.assertEqual(W.registry().get("projects", {}), original_projects)
        self.assertEqual(list(destination.base.iterdir()), [destination.target])

    def test_partial_transfer_failure_withdraws_stage_and_project(self):
        self.selected_folder()
        destination = R.Destination(self.url)
        original_projects = W.registry().get("projects", {})

        def broken_checkout(target, stage, _, check):
            (stage / "received.pack").write_bytes(b"partial download")
            raise W.Problem("import_network", "transfer interrupted", 502)

        with patch.object(R, "_download", side_effect=broken_checkout), \
             patch.object(contain, "ensure_profile", return_value={"ok": True}), \
             patch.object(safe_executor, "_delete_profile"):
            with self.assertRaises(W.Problem) as interrupted:
                R.import_project(destination, lambda: False, permissions.profile()["revision"])
        self.assertEqual(interrupted.exception.code, "import_network")
        self.assertFalse(destination.target.exists())
        self.assertEqual(W.registry().get("projects", {}), original_projects)
        self.assertEqual(list(destination.base.iterdir()), [])

    def test_git_limit_check_tolerates_queued_directory_removal_only_while_live(self):
        from loop import sandbox_windows

        checkout = self.root / "checkout"
        reftable = checkout / ".git" / "reftable"
        reftable.mkdir(parents=True)
        process = Mock(returncode=0)
        process.resume.return_value = 1
        process.poll.side_effect = [None, 0]
        real_scan = os.scandir
        removed = False

        def scan(path):
            nonlocal removed
            if Path(path) == reftable:
                # Git can remove the directory after its parent queued it.
                reftable.rmdir()
                removed = True
            return real_scan(path)

        with patch.object(sandbox_windows, "launch", return_value=(
            process, Mock(), io.BytesIO(b"git output"), io.BytesIO(),
        )), patch.object(os, "scandir", side_effect=scan):
            output = R._run_git(["git", "refs", "migrate"], checkout, {}, {}, checkout, lambda: None)
        self.assertTrue(removed)
        self.assertEqual(output, b"git output")

        reftable.mkdir()
        process.poll.side_effect = [0]
        with patch.object(sandbox_windows, "launch", return_value=(
            process, Mock(), io.BytesIO(), io.BytesIO(),
        )), patch.object(os, "scandir", side_effect=scan), self.assertRaises(FileNotFoundError):
            R._run_git(["git", "refs", "migrate"], checkout, {}, {}, checkout, lambda: None)

    def test_live_limit_check_rejects_a_missing_checkout_root(self):
        with self.assertRaises(FileNotFoundError):
            R._limit_checkout(self.root / "missing", live=True)

    def test_cancel_active_import_and_nonpublishing_interrupted_receipt(self):
        selected = self.selected_folder()
        began = threading.Event()

        def blocked_checkout(target, stage, _, check):
            (stage / "received.pack").write_bytes(b"partial download")
            began.set()
            while True:
                check()
                time.sleep(.01)

        with patch.object(R, "_download", side_effect=blocked_checkout), \
             patch.object(contain, "ensure_profile", return_value={"ok": True}), \
             patch.object(safe_executor, "_delete_profile"):
            status, started = R.route("POST", [], dict(url=self.url, confirm=True, workFolderRevision=selected["selectionRevision"]))
            self.assertEqual(status, 202)
            self.assertTrue(began.wait(5))
            self.assertEqual(R.route("POST", [started["id"], "cancel"], {})[1]["state"], "stopping")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                row = R.route("GET", [started["id"]], {})[1]
                if row["state"] != "running":
                    break
                time.sleep(.01)
            self.assertEqual((row["state"], row["code"]), ("cancelled", "cancelled"))
        self.assertEqual(list(Path(selected["projects"]).iterdir()), [])
        self.assertFalse(any(p["name"] == "Hello-World" for p in W.registry().get("projects", {}).values()))
        ident = "f" * 32
        W.atomic_json(R._receipt_path(ident), dict(id=ident, state="running"))
        self.assertEqual(R.route("GET", [ident], {})[1]["state"], "interrupted")

    def test_restart_cleans_abandoned_stage_with_matching_identity(self):
        base = Path(self.selected_folder()["projects"])
        base.mkdir()
        live = repository_staging.create(base)
        markers = ("abandoned", "replaced", "opened", "linked")
        # Use a real, exited owner process and retain its on-disk staging records.
        script = """
import os
from pathlib import Path
import stat
import sys
from loop import repository_staging

for name in sys.argv[2:]:
    stage = repository_staging.create(Path(sys.argv[1]))
    packed = stage.path / (name + ".pack")
    packed.write_bytes(name.encode())
    os.chmod(packed, stat.S_IREAD)
    print(stage.path.name)
"""
        child = subprocess.run([sys.executable, "-B", "-c", script, str(base), *markers],
                               env=dict(os.environ, HARNESS_DATA=str(self.root)),
                               capture_output=True, text=True, check=True, timeout=10,
                               creationflags=subprocess.CREATE_NO_WINDOW)
        abandoned, replaced, opened, linked = (base / name for name in child.stdout.splitlines())
        moved = base / "moved-stage"
        replaced.rename(moved)
        untracked = base / ".modot-import-0123456789ab"
        for folder in (replaced, untracked):
            folder.mkdir()
            (folder / "keep.txt").write_bytes(b"user data")
        project = projects.open_folder(str(opened), True)
        junction = linked / "external"
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                        "New-Item -ItemType Junction -Path $env:MODOT_TEST_LINK -Target $env:MODOT_TEST_TARGET"],
                       env=dict(os.environ, MODOT_TEST_LINK=str(junction), MODOT_TEST_TARGET=str(untracked)),
                       capture_output=True, check=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)

        repository_staging.recover()
        repository_staging.recover()

        self.assertFalse(abandoned.exists())
        self.assertTrue(live.path.is_dir())
        self.assertEqual((moved / "replaced.pack").read_bytes(), b"replaced")
        for folder in (replaced, untracked):
            self.assertEqual((folder / "keep.txt").read_bytes(), b"user data")
        self.assertEqual((opened / "opened.pack").read_bytes(), b"opened")
        self.assertEqual(projects.project(project["id"]), project)
        self.assertEqual((junction / "keep.txt").read_bytes(), b"user data")
