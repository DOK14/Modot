"""Focused regression tests for macOS/POSIX R1 & R2 backend adaptations."""

import errno
import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from loop import baseline, evidence, exclusive_file, paths, port_owner, runtime_facts as RF
from tools.test_conversations import ConversationFixture
from tools import test_context_modes as modes


class MacOsPortOwnerTests(unittest.TestCase):
    def test_parse_darwin_lsof_listen_and_established(self):
        listen_sample = "\n".join([
            "p101",
            "n127.0.0.1:8080",
            "p102",
            "n*:8080",
            "p103",
            "n[::1]:8080",
            "p104",
            "n[::ffff:127.0.0.1]:8080",
            "p105",
            "n192.168.1.9:8080",
            "p106",
            "n127.0.0.1:8080->127.0.0.1:54321",
        ])
        self.assertEqual(
            port_owner._parse_darwin_lsof(listen_sample, 8080, None),
            {101, 102, 103, 104},
        )
        est_sample = "\n".join([
            "p201",
            "n127.0.0.1:8080->127.0.0.1:54321",
            "p202",
            "n127.0.0.1:54321->127.0.0.1:8080",
            "p203",
            "n[::1]:8080->[::1]:54321",
            "p204",
            "n10.0.0.2:8080->10.0.0.3:54321",
        ])
        self.assertEqual(
            port_owner._parse_darwin_lsof(est_sample, 8080, 54321),
            {201, 203},
        )

    def test_darwin_owned_listener_verifies_descendant_and_birth_time(self):
        births = {10: "100", 20: "150", 30: "200", 99: "50"}
        with (
            patch.object(port_owner.os, "name", "posix"),
            patch.object(port_owner.sys, "platform", "darwin"),
            patch.object(port_owner.RT, "identity", side_effect=lambda p: births.get(p)),
            patch.object(
                port_owner,
                "_darwin_listeners",
                return_value=({30}, {30: 20, 20: 10, 10: 1}),
            ),
        ):
            self.assertTrue(port_owner.owned_listener(8080, 10, "100", 54321))
            self.assertFalse(port_owner.owned_listener(8080, 99, "50", 54321))
            self.assertFalse(port_owner.owned_listener(8080, 10, "999", 54321))


class MacOsBaselineTests(unittest.TestCase):
    def test_macos_sensitive_paths_blocked_without_project_false_positives(self):
        norm = lambda p, root=None: str(p).replace("\\", "/").rstrip("/").lower()
        with patch.object(baseline, "_norm", side_effect=norm):
            self.assertIsNotNone(baseline.hit("read", "/Users/alice/Library/Keychains/login.keychain-db"))
            self.assertIsNotNone(baseline.hit("write", "/Users/alice/Library/Keychains/login.keychain-db"))
            self.assertIsNotNone(baseline.hit("read", "/Users/alice/Library/Cookies/Cookies.binarycookies"))
            self.assertIsNotNone(
                baseline.hit("read", "/Users/alice/Library/Application Support/Google/Chrome/Default/Cookies")
            )
            self.assertIsNotNone(
                baseline.hit("read", "/Users/alice/Library/Application Support/Firefox/Profiles/abc/key4.db")
            )
            self.assertIsNotNone(
                baseline.hit("read", "/Users/alice/Library/Containers/com.apple.Safari/Data/Library/Cookies/Cookies.binarycookies")
            )
            self.assertIsNotNone(baseline.hit("write", "/Users/alice/Library/LaunchAgents/com.evil.plist"))
            self.assertIsNotNone(baseline.hit("write", "/Library/LaunchDaemons/com.evil.plist"))
            self.assertIsNotNone(baseline.hit("write", "/private/etc/hosts"))
            self.assertIsNotNone(baseline.hit("write", "/etc/hosts"))
            self.assertIsNotNone(baseline.hit("write", "/System/Library/CoreServices/foo"))
            # Reading /etc/hosts or normal project files named library/keychains must remain allowed.
            self.assertIsNone(baseline.hit("read", "/etc/hosts"))
            self.assertIsNone(baseline.hit("read", "/Users/alice/projects/app/library/keychains/doc.md"))
            self.assertIsNone(baseline.hit("write", "/Users/alice/projects/app/library/launchagents/note.txt"))

    def test_baseline_and_authority_paths_handle_mixed_case_apfs_data_root(self):
        from loop import authority_paths

        with tempfile.TemporaryDirectory(prefix="Modot-MixedCase-T-") as tmp:
            root = Path(tmp).resolve()
            plan = root / "runs" / "workbench" / "restoration-plans" / ("a" * 32 + ".json")
            plan.parent.mkdir(parents=True, exist_ok=True)
            plan.write_text("{}", encoding="utf-8")
            with (
                patch.object(authority_paths.sys, "platform", "darwin"),
                patch.object(authority_paths.P, "data_root", return_value=root),
            ):
                self.assertEqual(authority_paths.protected(plan, "write"), "protected_app_state")
                self.assertEqual(
                    authority_paths.protected(str(plan).lower(), "write"),
                    "protected_app_state",
                )
                self.assertIsNotNone(baseline.hit("write", plan))
                self.assertIsNotNone(baseline.hit("read", plan))


class PlatformPathsAndFactsTests(ConversationFixture, unittest.TestCase):
    owner = modes.ContextModeTests.owner

    def test_platform_user_bases(self):
        fake_home = Path(self.root) / "fake-home"
        with (
            patch.object(paths.sys, "platform", "darwin"),
            patch.object(paths.Path, "home", return_value=fake_home),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(paths.user_data_base(), fake_home / "Library" / "Application Support")
            self.assertEqual(paths.user_cache_base(), fake_home / "Library" / "Caches")
            self.assertEqual(
                paths.sandbox_lifecycle_root(),
                fake_home / "Library" / "Application Support" / "Modot" / "SandboxLifecycle",
            )
        with (
            patch.object(paths.sys, "platform", "linux"),
            patch.object(paths.Path, "home", return_value=fake_home),
            patch.dict(os.environ, {}, clear=True),
        ):
            self.assertEqual(paths.user_data_base(), fake_home / ".local" / "share")
            self.assertEqual(paths.user_cache_base(), fake_home / ".cache")
        with (
            patch.object(paths.sys, "platform", "win32"),
            patch.object(paths.Path, "home", return_value=fake_home),
            patch.dict(os.environ, {"LOCALAPPDATA": str(fake_home / "AppLocal")}, clear=True),
        ):
            self.assertEqual(paths.user_data_base(), fake_home / "AppLocal")
            self.assertEqual(paths.user_cache_base(), fake_home / "AppLocal")

    def test_runtime_facts_and_tool_description_match_platform(self):
        from loop.executor_core import ExecutorCore
        from loop.provider import Msg

        _, root, session, _, _ = self.owner("l0", calls=0)
        session.task_input = dict(id="facts", revision=1)
        core = ExecutorCore(session, root)
        messages = [Msg("user", "check platform facts")]
        RF.refresh(core, messages)
        collected = session.runtime_facts["facts"]
        runtimes = collected["host.runtimes"]["value"]
        perms = collected["host.permissions"]["value"]
        if os.name == "nt":
            self.assertIn("windows-powershell", runtimes["adapters"])
            self.assertEqual(perms["projectShell"], "appcontainer-project-overlay")
        else:
            self.assertIn("posix-shell", runtimes["adapters"])
            self.assertNotIn("windows-powershell", runtimes["adapters"])
            expected = "seatbelt-project-overlay" if sys.platform == "darwin" else "bubblewrap-project-overlay"
            self.assertEqual(perms["projectShell"], expected)

    def test_evidence_reports_platform_fuse_required_component(self):
        import json

        payload = json.dumps({"ok": False, "code": "project_fuse_missing", "error": "missing fuse"}).encode("utf-8")
        action = dict(
            id="act-fuse-1",
            runId="run-1",
            tool="run_project_check",
            state="failed",
            started=1,
            finished=2,
            evidenceRevision="rev-1",
            output={"state": "retained", "id": "act-fuse-1", "hash": hashlib.sha256(payload).hexdigest()},
        )
        with (
            patch.object(evidence, "detail", return_value=action),
            patch.object(evidence, "check_output_access", return_value=None),
            patch.object(evidence, "directory", return_value=Path(self.root)),
            patch.object(evidence, "_retained_bytes", return_value=payload),
        ):
            with patch.object(evidence.sys, "platform", "darwin"):
                mac_page = evidence.output("t1", "act-fuse-1", 0, None, readable=True)
            with patch.object(evidence.sys, "platform", "linux"):
                linux_page = evidence.output("t1", "act-fuse-1", 0, None, readable=True)
        self.assertEqual(mac_page.get("requiredComponent"), "macfuse")
        self.assertEqual(linux_page.get("requiredComponent"), "fuse3")


@unittest.skipUnless(os.name == "posix", "POSIX atomic CAS write tests")
class PosixExclusiveFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="modot-excl-")
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def _sha(self, raw):
        return hashlib.sha256(raw).hexdigest()

    def test_create_update_delete_and_mode_preservation(self):
        target = self.root / "sub" / "item.txt"
        target.parent.mkdir()
        created = exclusive_file.write(target, self.root, b"v1\n", None, 1024)
        self.assertEqual(created, b"v1\n")
        self.assertEqual(target.read_bytes(), b"v1\n")
        os.chmod(target, 0o751)

        with self.assertRaises(exclusive_file.Conflict) as exists_err:
            exclusive_file.write(target, self.root, b"dup", None, 1024)
        self.assertEqual(exists_err.exception.code, "revision_conflict")

        with self.assertRaises(exclusive_file.Conflict) as mismatch_err:
            exclusive_file.write(target, self.root, b"v2", self._sha(b"wrong"), 1024)
        self.assertEqual(mismatch_err.exception.code, "revision_conflict")
        self.assertEqual(target.read_bytes(), b"v1\n")

        updated = exclusive_file.write(target, self.root, b"v2\n", self._sha(b"v1\n"), 1024)
        self.assertEqual(updated, b"v2\n")
        self.assertEqual(target.read_bytes(), b"v2\n")
        self.assertEqual(stat.S_IMODE(target.lstat().st_mode), 0o751)

        with self.assertRaises(exclusive_file.Conflict) as del_mismatch:
            exclusive_file.write(target, self.root, None, self._sha(b"v1\n"), 1024)
        self.assertEqual(del_mismatch.exception.code, "revision_conflict")
        self.assertTrue(target.exists())

        self.assertIsNone(exclusive_file.write(target, self.root, None, self._sha(b"v2\n"), 1024))
        self.assertFalse(target.exists())

    def test_concurrent_competing_edit_rolls_back_and_preserves_external_change(self):
        from loop import posix_publish

        target = self.root / "race.txt"
        target.write_bytes(b"before")
        real_rename = posix_publish._rename
        injected = {"done": False}

        def racing_rename(src, dst, *, exchange=False):
            if exchange and not injected["done"]:
                injected["done"] = True
                target.write_bytes(b"concurrent human edit")
            return real_rename(src, dst, exchange=exchange)

        with patch.object(posix_publish, "_rename", side_effect=racing_rename):
            with self.assertRaises(exclusive_file.Conflict) as err:
                exclusive_file.write(target, self.root, b"restored", self._sha(b"before"), 1024)
        self.assertEqual(err.exception.code, "revision_conflict")
        self.assertEqual(target.read_bytes(), b"concurrent human edit")

    def test_rejects_symlink_hardlink_escape_and_unsupported_fs(self):
        real = self.root / "real.txt"
        real.write_bytes(b"hello")
        link = self.root / "link.txt"
        link.symlink_to(real)
        with self.assertRaises(exclusive_file.Conflict) as sym_err:
            exclusive_file.write(link, self.root, b"x", self._sha(b"hello"), 1024)
        self.assertEqual(sym_err.exception.code, "linked_file")

        hard = self.root / "hard.txt"
        os.link(real, hard)
        with self.assertRaises(exclusive_file.Conflict) as hard_err:
            exclusive_file.write(hard, self.root, b"x", self._sha(b"hello"), 1024)
        self.assertEqual(hard_err.exception.code, "linked_file")
        hard.unlink()

        sub = self.root / "dir"
        sub.mkdir()
        (sub / "f.txt").write_bytes(b"inside")
        alias = self.root / "alias"
        alias.symlink_to(sub)
        with self.assertRaises(exclusive_file.Conflict) as dir_link_err:
            exclusive_file.write(alias / "f.txt", self.root, b"x", self._sha(b"inside"), 1024)
        self.assertEqual(dir_link_err.exception.code, "linked_file")

        outside = self.root.parent / "outside.txt"
        with self.assertRaises(exclusive_file.Conflict) as esc_err:
            exclusive_file.write(outside, self.root, b"x", None, 1024)
        self.assertEqual(esc_err.exception.code, "path_escape")

        from loop import posix_publish

        with patch.object(posix_publish, "_rename", side_effect=OSError(errno.ENOTSUP, "unsupported")):
            with self.assertRaises(exclusive_file.Conflict) as unsup_err:
                exclusive_file.write(real, self.root, b"new", self._sha(b"hello"), 1024)
        self.assertEqual(unsup_err.exception.code, "unsupported_platform")
        self.assertEqual(real.read_bytes(), b"hello")


if __name__ == "__main__":
    unittest.main()
