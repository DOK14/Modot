"""Focused tests for macOS/POSIX R3 adaptations: Keychain vault, duplex plugins, repo import."""

import ctypes
import hashlib
import hmac
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from loop import (
    permissions,
    plugin_connections as PC,
    plugins,
    projects,
    repository_import as RI,
    repository_ssh as RSSH,
    safe_executor as SX,
    work_folders,
    workbench as W,
)
from tools.test_conversations import ConversationFixture
from tools import test_plugin_packages as plugin_fixtures


def _test_xor_cipher(enc_key, iv, data, encrypt):
    """Deterministic test-only stream cipher for exercising Encrypt-then-MAC framing off-macOS."""
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hmac.new(enc_key, iv + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(data, out))


class MacOsKeychainVaultTests(ConversationFixture, unittest.TestCase):
    package = plugin_fixtures.PluginTests.package
    installed = plugin_fixtures.PluginTests.installed

    def test_encrypt_then_mac_envelope_roundtrip_and_tamper_rejection(self):
        master = os.urandom(32)
        other = os.urandom(32)
        plaintext = b'{"accessToken":"tok_synthetic_12345","url":"https://example.test/mcp"}'
        sealed = PC._vault_seal(master, plaintext, cipher_fn=_test_xor_cipher)
        self.assertTrue(sealed.startswith(PC._DARWIN_VAULT_MAGIC))
        self.assertNotIn(b"tok_synthetic_12345", sealed)
        self.assertEqual(PC._vault_open(master, sealed, cipher_fn=_test_xor_cipher), plaintext)

        with self.assertRaises(ValueError):
            PC._vault_open(other, sealed, cipher_fn=_test_xor_cipher)

        # Flip 1 bit in ciphertext: must fail MAC verification before calling decrypt cipher.
        tampered = bytearray(sealed)
        tampered[22] ^= 0x01
        called = []

        def guard_cipher(*args):
            called.append(True)
            return _test_xor_cipher(*args)

        with self.assertRaises(ValueError):
            PC._vault_open(master, bytes(tampered), cipher_fn=guard_cipher)
        self.assertEqual(called, [], "MAC must reject tampered ciphertext before decryption")

        # Truncated or bad-magic blobs must also fail.
        with self.assertRaises(ValueError):
            PC._vault_open(master, b"BAD!" + sealed[4:], cipher_fn=_test_xor_cipher)
        with self.assertRaises(ValueError):
            PC._vault_open(master, b"MDV1short", cipher_fn=_test_xor_cipher)

    def test_darwin_crypt_attaches_reads_and_detects_vault_tamper(self):
        master = os.urandom(32)
        item = self.installed(self.package("https://mcp.example.test/mcp"))
        pid = item["id"]
        secret = dict(method="oauth", accessToken="darwin.synthetic.token.999")
        with (
            patch.object(PC.sys, "platform", "darwin"),
            patch.object(PC, "_darwin_master_key", return_value=master) as mk,
            patch.object(PC, "_darwin_aes_cbc", side_effect=_test_xor_cipher),
        ):
            attached = PC.attach(pid, "notes", 1, secret)
            self.assertTrue(attached["connected"])
            mk.assert_called_with(create=True)
            pkg = plugins.state()["plugins"][pid]
            ref = pkg["connections"]["notes"]["ref"]
            raw_file = PC.vault(ref).read_text(encoding="utf-8")
            self.assertNotIn("darwin.synthetic.token.999", raw_file)
            self.assertEqual(PC.authorization(pkg, pkg["servers"][0]), "Bearer darwin.synthetic.token.999")

            # Corrupt stored blob -> 409 plugin_vault.
            broken = json.loads(raw_file)
            broken["data"] = broken["data"][:-4] + "AAAA"
            PC.vault(ref).write_text(json.dumps(broken), encoding="utf-8")
            with self.assertRaises(W.Problem) as err:
                PC.authorization(pkg, pkg["servers"][0])
            self.assertEqual(err.exception.code, "plugin_vault")

    def test_non_darwin_posix_fails_closed(self):
        with patch.object(PC.sys, "platform", "linux"):
            with self.assertRaises(W.Problem) as err:
                PC.crypt(b"secret", True)
            self.assertEqual(err.exception.code, "plugin_vault")
            self.assertEqual(err.exception.status, 503)

    def test_darwin_master_key_creates_on_miss_and_reads_on_hit(self):
        store = {}
        buffers = []

        class FakeSecurity:
            def SecKeychainFindGenericPassword(self, _kc, slen, service, alen, account, len_ptr, data_ptr, _ref):
                key = (service[:slen], account[:alen])
                val = store.get(key)
                if val is None:
                    return PC._ERR_SEC_ITEM_NOT_FOUND
                buf = ctypes.create_string_buffer(val, len(val))
                buffers.append(buf)
                len_ptr._obj.value = len(val)
                data_ptr._obj.value = ctypes.addressof(buf)
                return 0

            def SecKeychainAddGenericPassword(self, _kc, slen, service, alen, account, plen, pdata, _ref):
                key = (service[:slen], account[:alen])
                if key in store:
                    return PC._ERR_SEC_DUPLICATE_ITEM
                store[key] = bytes(pdata[:plen])
                return 0

            def SecKeychainItemFreeContent(self, _attr, _ptr):
                return 0

        with patch.object(PC, "_darwin_security_lib", return_value=FakeSecurity()):
            with self.assertRaises(W.Problem) as missing:
                PC._darwin_master_key(create=False)
            self.assertEqual(missing.exception.code, "plugin_vault")

            created = PC._darwin_master_key(create=True)
            self.assertEqual(len(created), 32)
            loaded = PC._darwin_master_key(create=False)
            self.assertEqual(loaded, created)


class PosixRepositoryImportTests(ConversationFixture, unittest.TestCase):
    def test_posix_git_deps_helper(self):
        self.assertIsNone(RI._posix_git_deps("/usr/bin/git"))
        self.assertEqual(
            RI._posix_git_deps("/opt/homebrew/bin/git"),
            Path("/opt/homebrew/bin/git").resolve().parent.parent,
        )

    @unittest.skipUnless(os.name == "posix", "POSIX OpenSSH and isolated bundle import")
    def test_openssh_discovery_and_symlink_rejection(self):
        ssh = RSSH.openssh("ssh")
        self.assertTrue(ssh.is_file())
        with tempfile.TemporaryDirectory(prefix="modot-lim-") as tmp:
            root = Path(tmp)
            (root / "a.txt").write_bytes(b"ok")
            (root / "bad").symlink_to(root / "a.txt")
            with self.assertRaises(W.Problem) as err:
                RI._limit_checkout(root)
            self.assertEqual(err.exception.code, "import_link")

    @unittest.skipUnless(os.name == "posix", "Real POSIX sandboxed repository bundle import")
    def test_real_posix_sandbox_imports_bundle_and_publishes_without_overwrite(self):
        # 1. Build a real local Git repository and pack its default branch into a bundle.
        origin = self.root / "origin-repo"
        origin.mkdir()
        git = W.git_exe()
        self.assertTrue(git)
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Modot Test",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Modot Test",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        subprocess.run([git, "init", "-b", "main"], cwd=origin, env=env, check=True, stdout=subprocess.DEVNULL)
        (origin / "README.md").write_text("# Imported via POSIX sandbox\n", encoding="utf-8")
        subprocess.run([git, "add", "README.md"], cwd=origin, env=env, check=True, stdout=subprocess.DEVNULL)
        subprocess.run([git, "commit", "-m", "initial"], cwd=origin, env=env, check=True, stdout=subprocess.DEVNULL)
        head = subprocess.check_output([git, "rev-parse", "HEAD"], cwd=origin, env=env).decode().strip()
        bundle_src = self.root / "fixture.bundle"
        subprocess.run(
            [git, "bundle", "create", str(bundle_src), "main"],
            cwd=origin, env=env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

        # 2. Configure work folder and run full import_project through real Bubblewrap/Seatbelt.
        selected = self.root / "work"
        selected.mkdir()
        work_folders.configure(str(selected))
        url = "https://github.com/octocat/posix-sample.git"
        destination = RI.Destination(url)

        def fake_fetch(dest, bundle_path, addresses, check):
            check()
            shutil.copyfile(bundle_src, bundle_path)
            return "main", head

        rev = permissions.profile()["revision"]
        with (
            patch.object(RI, "public_addresses", return_value="93.184.216.34"),
            patch.object(RI, "_fetch_public_https_bundle", side_effect=fake_fetch),
        ):
            receipt = RI.import_project(destination, lambda: False, rev)

        self.assertTrue(receipt["ok"], receipt)
        target = Path(receipt["destination"])
        self.assertEqual(target, selected / "projects" / "posix-sample")
        self.assertEqual(receipt["head"], head)
        self.assertEqual(receipt["branch"], "main")
        self.assertIn(receipt["isolation"], {"seatbelt-public-https", "bubblewrap-public-https"})
        self.assertEqual((target / "README.md").read_text(encoding="utf-8"), "# Imported via POSIX sandbox\n")
        origin_url = subprocess.check_output([git, "remote", "get-url", "origin"], cwd=target).decode().strip()
        self.assertEqual(origin_url, url)
        # No leftover staging directory beside target.
        leftovers = [p.name for p in (selected / "projects").iterdir() if p.name.startswith(".modot-import-")]
        self.assertEqual(leftovers, [])
        # Second import to same name refuses without overwriting.
        with self.assertRaises(W.Problem) as dup:
            RI.Destination(url)
        self.assertEqual(dup.exception.code, "import_destination_exists")

    @unittest.skipUnless(os.name == "posix", "POSIX plugin sandbox cleanup check")
    def test_posix_plugin_sandbox_rejects_non_python_and_cleans_up_on_kill(self):
        pkg = self.root / "plug"
        pkg.mkdir()
        (pkg / "loop.py").write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
        with self.assertRaises(W.Problem) as bad:
            SX.start(["/bin/sh", "-c", "echo hi"], cwd=pkg, duplex=True, minimal_runtime=True)
        self.assertEqual(bad.exception.code, "unsupported_runtime")

        proc = SX.start(
            ["python", "./loop.py"],
            cwd=pkg,
            duplex=True,
            minimal_runtime=True,
            memory=256 * 1024 * 1024,
            processes=1,
            time_limit=15,
        )
        base = proc.base
        self.assertTrue(base.is_dir())
        proc.kill()
        for s in (proc.stdin, proc.stdout, proc.stderr):
            if s:
                s.close()
        self.assertFalse(base.exists(), "killing duplex plugin must retire its ephemeral base dir")


if __name__ == "__main__":
    unittest.main()
