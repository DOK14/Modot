"""Session SSH import regressions. The optional SSH fixture uses ephemeral keys and a loopback server."""
import asyncio
import csv
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from loop import permissions, repository_import as R, repository_ssh as S, work_folders, workbench as W
from tools.test_conversations import ConversationFixture


def git(cwd, *args):
    return subprocess.check_output([W.git_exe(), *args], cwd=cwd, stderr=subprocess.PIPE).decode().strip()


def serve_fixture(box, *, public_registration=False):
    import asyncssh

    server_key = asyncssh.generate_private_key("ssh-ed25519")
    user_key = asyncssh.generate_private_key("ssh-ed25519")
    user_key.write_private_key(box / "identity")
    wrong = asyncssh.generate_private_key("ssh-ed25519")
    wrong.write_private_key(box / "wrong-identity")
    principal = next(csv.reader(subprocess.check_output(
        ["whoami.exe", "/user", "/FO", "CSV", "/NH"], encoding="mbcs").splitlines()))[1]
    for filename in ("identity", "wrong-identity"):
        subprocess.run(["icacls.exe", str(box / filename), "/inheritance:r", "/grant:r", "*" + principal + ":F"],
                       stdout=subprocess.DEVNULL, check=True)

    class Server(asyncssh.SSHServer):
        def begin_auth(self, username):
            return True

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            if public_registration:
                try:
                    return username == "git" and key == asyncssh.read_public_key(box / "accepted.pub")
                except (OSError, ValueError):
                    return False
            return username == "git" and key == user_key.convert_to_public()

    async def serve(connection):
        if connection.command == "git-upload-pack '/team/wait.git'":
            (box / "waiting").touch()
            await connection.stdin.read()
            connection.exit(0)
            return
        if connection.command not in {"git-upload-pack 'team/sample.git'", "git-upload-pack '/team/sample.git'"}:
            connection.exit(1)
            return
        child = await asyncio.create_subprocess_exec(W.git_exe(), "upload-pack", str(box / "origin"),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

        async def forward(reader, writer):
            try:
                while block := await reader.read(65536):
                    writer.write(block)
                    await writer.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                try:
                    writer.write_eof()
                except (OSError, RuntimeError):
                    pass

        incoming = asyncio.create_task(forward(connection.stdin, child.stdin))
        try:
            await forward(child.stdout, connection.stdout)
            connection.exit(await child.wait())
        finally:
            incoming.cancel()
            if child.returncode is None:
                child.kill()
                await child.wait()

    async def main():
        async with await asyncssh.listen("127.0.0.1", 0, server_factory=Server, server_host_keys=[server_key],
                                         process_factory=serve, encoding=None) as listener:
            port = listener.get_port()
            (box / "hosts").write_bytes(f"[fixture.example]:{port} ".encode() + server_key.export_public_key())
            port_file = box / "port.tmp"
            port_file.write_text(str(port))
            port_file.replace(box / "port")
            while not (box / "stop").exists():
                await asyncio.sleep(.1)

    asyncio.run(main())


class PrivateAddressTests(unittest.TestCase):
    def test_transport_failure_facts_remain_distinct(self):
        cases = {
            b"Host key verification failed.": "ssh_host_untrusted",
            b"Permission denied (publickey).": "ssh_access_denied",
            b"sign_and_send_pubkey: signing failed: agent refused operation": "ssh_identity_locked",
            b"ssh: connect to host fixture.example: Connection timed out": "import_network",
            b"remote: repository not found": "ssh_repository_path",
            b"connection closed without a diagnostic": "ssh_repository_unavailable",
        }
        for message, code in cases.items():
            with self.subTest(code=code):
                self.assertEqual(S._transport_failure(message).code, code)

    def test_ssh_address_is_data_and_preserves_relative_and_absolute_paths(self):
        self.assertEqual(S.source("git@git.code.tencent.com:org/sub/repo.git")[1:],
                         ("git.code.tencent.com","repo","org/sub/repo.git",22))
        self.assertEqual(S.source("ssh://git@example.org:2222/org/repo.git")[3:], ("/org/repo.git",2222))
        for url in ("https://example.org/a/b", "ssh://user:pass@example.org/a", "git@host:-cmd",
                    "git@example.org:--help", "ssh://git@host.example:0/a", "git@..:a/b",
                    "git@example.org:a/../b", "git@example.org:a/;cmd", "git@example.org:a/'b",
                    "git@example.org:a//b", "git@127.0.0.1:a/b"):
            with self.subTest(url=url), self.assertRaises(W.Problem):
                S.source(url)


@unittest.skipUnless(sys.platform == "win32", "Windows AppContainer")
class PrivateImportTests(ConversationFixture, unittest.TestCase):
    def test_private_tool_requires_a_real_executor_and_an_individual_approval(self):
        url = "git@example.org:team/sample.git"
        selected = self.root / "work"
        selected.mkdir()
        work_folders.configure(str(selected))
        self.assertEqual(R.private_tool(url)["code"], "import_scope")
        with patch("loop.tools.current_call", return_value=dict(sessionId="example",role="executor",nativeExecutor=True)), \
                patch.object(R.projects,"conversation",return_value={}), \
                patch.object(permissions,"authorize",side_effect=W.Problem("denied","denied",403)) as approval, \
                patch.object(R, "import_project") as publish:
            self.assertEqual(R.private_tool(url)["code"], "denied")
            action = approval.call_args.args[0]
            self.assertEqual(action["url"], url)
            self.assertEqual(Path(action["destination"]), selected / "projects" / "sample")
            self.assertTrue(approval.call_args.kwargs["human_only"])
            publish.assert_not_called()
            self.assertFalse((selected / "projects" / "sample").exists())

    def test_real_authenticated_transport_and_sandboxed_checkout(self):
        try:
            import asyncssh
            import dulwich
        except ImportError:
            self.skipTest("Install dulwich and the optional asyncssh test fixture")
        box = self.root / "ssh-fixture"
        box.mkdir()
        git(box, "init", "-q", "-b", "main", "origin")
        remote = box / "origin"
        (remote / "README.md").write_bytes(b"private fixture\n")
        (remote / ".gitattributes").write_bytes(b"README.md -text\n")
        git(remote, "add", "README.md", ".gitattributes")
        git(remote, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "one")
        head = git(remote, "rev-parse", "HEAD")
        with (box / "fixture-errors").open("wb") as err:
            server = subprocess.Popen([sys.executable, "-B", "-m", "tools.test_private_repository_import", "--serve", str(box)],
                                      cwd=Path(__file__).resolve().parents[1], stdout=subprocess.DEVNULL, stderr=err)
            try:
                for _ in range(400):
                    if (box / "port").exists() or server.poll() is not None:
                        break
                    time.sleep(.05)
                self.assertTrue((box / "port").is_file(), f"SSH fixture did not start (exit={server.poll()})")
                port = int((box / "port").read_text())
                directory = self.root / "workspace"
                directory.mkdir()
                work_folders.configure(str(directory))
                base = S._ssh_argv
                url = f"ssh://git@fixture.example:{port}/team/sample.git"
                dest = R.Destination(url, "sample", private=True)
                def invoke(identity, hosts, target=dest, stopped=lambda: False):
                    def argv(target, ip):
                        args = base(target, ip)
                        return [args[0], "-i", str(box / identity), "-oIdentitiesOnly=yes", "-oGlobalKnownHostsFile=none",
                                "-o", 'UserKnownHostsFile="' + str(box / hosts) + '"', *args[1:]]
                    with patch.object(R, "public_addresses",return_value="127.0.0.1"), patch.object(S,"_ssh_argv",side_effect=argv):
                        return R.import_project(target, stopped, permissions.profile()["revision"])
                for ident, hosts, expected in (("identity","missing-hosts","ssh_host_untrusted"),
                                                ("wrong-identity","hosts","ssh_access_denied")):
                    with self.subTest(expected=expected), self.assertRaises(W.Problem) as rejected:
                        invoke(ident, hosts)
                    self.assertEqual(rejected.exception.code,expected)
                    self.assertFalse(dest.target.exists())
                receipt = invoke("identity", "hosts")
                self.assertEqual(receipt["isolation"],"ssh-transport-appcontainer-checkout")
                self.assertEqual(receipt["head"],head)
                self.assertEqual(receipt["branch"],"main")
                self.assertTrue(receipt["projectId"] and receipt["resourceId"])
                self.assertEqual((dest.target / "README.md").read_bytes(),b"private fixture\n")
                self.assertEqual(git(dest.target,"remote","get-url","origin"),url)
                self.assertEqual(git(dest.target,"status","--porcelain"),"")
                self.assertEqual(list(dest.base.iterdir()), [dest.target])
                with self.assertRaises(W.Problem) as collision:
                    R.Destination(url, "sample", private=True)
                self.assertEqual(collision.exception.code,"import_destination_exists")
                waiting = box / "waiting"
                held = R.Destination(f"ssh://git@fixture.example:{port}/team/wait.git", "unfinished", private=True)
                with self.assertRaises(W.Problem) as cancelled:
                    invoke("identity", "hosts", held, waiting.exists)
                self.assertEqual(cancelled.exception.code, "cancelled")
                self.assertTrue(waiting.is_file())
                waiting.unlink()

                # A repeated selection leaves the permission revision intact.
                permissions.change_preset(dict(mode="auto", expectedRevision=permissions.default_profile()["revision"]))
                def revoke_when_connected():
                    if waiting.exists():
                        waiting.unlink()
                        current = permissions.default_profile()
                        permissions.change_preset(dict(mode="ask", expectedRevision=current["revision"]))
                    return False

                with self.assertRaises(W.Problem) as revoked:
                    invoke("identity", "hosts", held, revoke_when_connected)
                self.assertEqual(revoked.exception.code, "approval_revoked")
                self.assertEqual(list(dest.base.iterdir()), [dest.target])
            finally:
                (box / "stop").touch()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        serve_fixture(Path(sys.argv[2]))
    else:
        unittest.main()
