"""Exercise the normal workbench process API against a real OS sandbox."""
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from loop import check_material, workbench as W


@unittest.skipUnless(os.name == "posix", "POSIX execution")
class IsolatedChecks(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='项目 # "检查" '))
        self.root = Path(directory).resolve()
        self.project = self.root / "checkout"
        self.project.mkdir()
        (self.project / "sample.py").write_text("value = 17\n")
        (self.project / ".env").write_text("EXCLUDED=1")
        (self.root / "private").write_text("outside")
        self.enterContext(patch.dict(os.environ, HARNESS_DATA=str(self.root / "data"), MODOT_PRIVATE="secret"))
        self.workspace = W.register(str(self.project))

    def wait(self, run, *, ready=False):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            page = W.process_output(run["id"])
            row = page["process"]
            if ready and "READY" in page["text"]:
                return
            if row["state"] == "unknown":
                self.fail(page)
            if "cleanup" in row.get("timingsMs", {}):
                self.assertFalse(ready, page)
                self.assertNotIn("cleanupError", row)
                self.assertFalse(Path(row["executionEnvironment"]["temporaryDirectory"]).parent.exists())
                return page
            time.sleep(.03)
        self.fail(page)

    def test_readonly_check_and_artifact(self):
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        script = f"""
import os, socket, sys, tempfile
from pathlib import Path
import sample
assert sample.value == 17
assert 'MODOT_PRIVATE' not in os.environ
assert not Path('.env').exists()
with tempfile.TemporaryFile() as f:
    f.write(b'temp')
for path, mode in [("sample.py", "w"), ({str(self.root / "private")!r}, "r"),
                   ({str(self.project / "leak")!r}, "w")]:
    try:
        open(path, mode).close()
    except OSError:
        continue
    raise AssertionError((path, mode))
try:
    socket.create_connection({listener.getsockname()!r}, timeout=1).close()
except OSError:
    pass
else:
    raise AssertionError("host network reachable")
Path(".harness-check/result.txt").write_text("artifact")
print("检查完成")
print("diagnostic", file=sys.stderr)
"""
        run = W.launch(self.workspace, ["python", ".harness-check/input.py"], force_isolated=True,
                       readonly_source=True, separate_output=True,
                       stage_material=lambda path: check_material.stage(path, script.encode()),
                       retain_output=lambda path: (path / ".harness-check/result.txt").read_text())
        page = self.wait(run)
        self.assertEqual(page["process"]["exitCode"], 0, page)
        self.assertEqual(page["process"]["retainedOutput"], "artifact")
        self.assertIn("检查完成", W.process_output(run["id"], stream="stdout")["text"])
        self.assertEqual(W.process_output(run["id"], stream="stderr")["text"].strip(), "diagnostic")
        self.assertFalse((self.project / "leak").exists())
        self.assertFalse((self.project / ".harness-check").exists())

    def test_shell_in_subdirectory_and_background_cleanup(self):
        folder = self.project / "目录 # one"
        folder.mkdir()
        script = folder / "check"
        script.write_text("#!/bin/sh\nsleep 60 &\necho trial > marker\npython -c 'import sample; print(sample.value)'\n")
        script.chmod(0o700)
        run = W.launch(self.workspace, ["/bin/sh", "-c", "./check && cat marker"], working_directory=folder.name)
        page = self.wait(run)
        self.assertEqual(page["process"]["exitCode"], 0, page)
        self.assertEqual(page["text"].splitlines(), ["17", "trial"])
        self.assertFalse((folder / "marker").exists())

    def test_stop_and_failed_exit(self):
        page = self.wait(W.launch(self.workspace, ["/bin/sh", "-c", "exit 7"]))
        self.assertEqual(page["process"]["exitCode"], 7, page)
        run = W.launch(self.workspace, ["/bin/sh", "-c", "echo READY; sleep 60"])
        self.wait(run, ready=True)
        W.stop_process(run["id"])
        self.assertEqual(self.wait(run)["process"]["state"], "interrupted")

    def test_force_isolated_overrides_full_access_and_reuses_named_environment(self):
        from loop import permissions, verification_workspace as pool
        permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=permissions.profile()["revision"]))
        run = W.launch(self.workspace, ["/bin/sh", "-c", "echo trial > proof"], force_isolated=True)
        self.assertEqual(self.wait(run)["process"]["exitCode"], 0)
        self.assertFalse((self.project / "proof").exists())
        scope = ("session", "task:env", str(self.project))
        first = W.launch(
            self.workspace,
            ["/bin/sh", "-c", 'echo cached > "$MODOT_TEST_ENV/state.txt"'],
            force_isolated=True,
            workspace_scope=scope,
            environment_id="new",
        )
        self.assertEqual(self.wait(first)["process"]["exitCode"], 0)
        env_id = first["environmentId"]
        self.assertTrue(env_id)
        second = W.launch(
            self.workspace,
            ["/bin/sh", "-c", 'cat "$MODOT_TEST_ENV/state.txt"'],
            force_isolated=True,
            workspace_scope=scope,
            environment_id=env_id,
        )
        page = self.wait(second)
        self.assertEqual(page["process"]["exitCode"], 0, page)
        self.assertEqual(page["text"].strip(), "cached")
        listing = pool.environments(scope)
        self.assertEqual(len(listing["environments"]), 1)
        self.assertEqual(listing["environments"][0]["environmentId"], env_id)
        self.assertEqual(listing["environments"][0]["preparedEntryCount"], 1)
        pool.environments(scope, env_id, remove=True)
        with self.assertRaises(W.Problem) as missing:
            W.launch(
                self.workspace,
                ["/bin/sh", "-c", "exit 0"],
                force_isolated=True,
                workspace_scope=scope,
                environment_id=env_id,
            )
        self.assertEqual(missing.exception.code, "environment_unavailable")

    def test_seatbelt_paths_are_data_and_command_arguments_stay_separate(self):
        from loop import posix_sandbox as sandbox
        base = self.root
        command = ["/bin/sh", "-c", 'echo "$HOME"']
        args = sandbox._isolate(("seatbelt", "/usr/bin/sandbox-exec"), base, self.project,
                                self.project, Path(sys.executable), command)
        self.assertIn("-DBASE=" + str(base), args)
        policy = args[args.index("-p") + 1]
        self.assertNotIn(str(base), policy)
        self.assertIn(f"-DANC0={base.parents[-2]}", args)
        self.assertIn('(param "ANC0")', policy)
        self.assertEqual(args[args.index("--") + 1:], command)

    def test_missing_or_failed_launcher_never_runs_user_code(self):
        args = ["/bin/sh", "-c", "echo SHOULD_NOT_RUN"]
        with patch("loop.posix_sandbox.sys.platform", "unsupported"):
            with self.assertRaises(W.Problem) as denied:
                W.launch(self.workspace, args)
            self.assertEqual(denied.exception.code, "sandbox_unavailable")
        with patch("loop.posix_sandbox._launcher", return_value=("seatbelt", "/usr/bin/false")):
            page = self.wait(W.launch(self.workspace, args))
        self.assertNotEqual(page["process"]["exitCode"], 0)
        self.assertNotIn("SHOULD_NOT_RUN", page["text"])

    def test_copy_refuses_link_and_revalidates_before_spawn(self):
        link = self.project / "redirect"
        link.symlink_to(self.root / "private")
        with self.assertRaises(W.Problem) as denied:
            W.launch(self.workspace, ["/bin/sh", "-c", "exit 0"])
        self.assertEqual(denied.exception.code, "cache_changed")
        link.unlink()
        W.git(self.workspace, ["init", "-b", "dev"])
        W.git(self.workspace, ["add", "sample.py"])
        W.git(self.workspace, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "commit", "-m", "input"])
        staged = []
        def change(path):
            staged.append(path)
            (self.project / "sample.py").write_text("value = 23\n")
        with self.assertRaises(W.Problem) as conflict:
            W.launch(self.workspace, ["/bin/sh", "-c", "exit 0"], stage_material=change, force_isolated=True)
        self.assertEqual(conflict.exception.code, "revision_conflict")
        self.assertFalse(staged[0].exists())

    def test_plain_directory_rechecks_same_length_edits_and_ignores_private_inputs(self):
        original = W.check_source_state(self.workspace)["revision"]
        self.assertTrue(original.startswith("folder:"))
        (self.project / ".env").write_text("EXCLUDED=2")
        run = W.launch(self.workspace, ["python", "-c", "import sample; print(sample.value)"])
        self.assertEqual(self.wait(run)["text"].strip(), "17")
        self.assertEqual(run["revision"], original)
        source = self.project / "sample.py"
        stamp = source.stat()
        source.write_text("value = 23\n")
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        with self.assertRaises(W.Problem) as conflict:
            W.launch(self.workspace, ["python", "-c", "print(0)"], expected_revision=original)
        self.assertEqual(conflict.exception.code, "revision_conflict")
        self.assertNotEqual(W.check_source_state(self.workspace)["revision"], original)
        self.assertFalse((self.project / ".git").exists())

    def test_fixed_parser_seekable_input_and_no_host_fallback(self):
        from loop import parser_process
        source = self.root / "data.csv"
        source.write_bytes(b"column\nORIGINAL_ONLY\n")
        request = {"format": "csv", "hash": W.digest(source.read_bytes())}
        with source.open("rb") as handle:
            p = parser_process.start("document", request, readonly_input=handle)
            raw, err = p.communicate(timeout=10)
            self.assertEqual(p.returncode, 0, err)
            self.assertIn(b"ORIGINAL_ONLY", raw)
            self.assertEqual(p.isolation, "seatbelt-parser" if sys.platform == "darwin" else "bubblewrap-parser")
        with source.open("rb") as handle, patch("loop.posix_sandbox.sys.platform", "unsupported"):
            with self.assertRaises(W.Problem) as denied:
                parser_process.start("document", request, readonly_input=handle)
            self.assertEqual(denied.exception.code, "sandbox_unavailable")

    def test_code_check_marks_missing_sandbox_or_fuse_as_unexecuted_and_blocked(self):
        from loop import code_service as C
        for code in ("sandbox_unavailable", "project_fuse_missing"):
            with self.subTest(code=code):
                op = dict(id="a" * 32, operation="check", beforeRevision="rev-1",
                          target=dict(argv=["python", "-c", "print(1)"]))
                result = dict(ok=False, code=code, error="blocked")
                with patch.object(C, "finish") as finish:
                    C._record_operation_failure(
                        dict(id="chat-1"), self.workspace, op, {}, W.Problem(code, "blocked", 503),
                        result, history_id=None, background=None, effect_started=False)
                self.assertEqual(result["execution"], dict(executed=False, state="failed", exitCode=None))
                self.assertEqual(result["verification"], dict(status="blocked", revision="rev-1"))
                finish.assert_called_once()

    def test_command_resolution_distinguishes_missing_unsupported_and_allowed_binaries(self):
        from loop import posix_sandbox as sandbox
        python = Path(sys.executable).resolve(strict=True)
        sandbox_path = f"{python.parent}:/usr/bin:/bin"
        self.assertEqual(sandbox._resolve_command("python", self.project, self.project, python, sandbox_path),
                         (str(python), True))
        self.assertEqual(sandbox._resolve_command("/bin/sh", self.project, self.project, python, sandbox_path),
                         ("/bin/sh", False))
        local_script = self.project / "run.sh"
        local_script.write_text("#!/bin/sh\nexit 0\n")
        self.assertEqual(sandbox._resolve_command("./run.sh", self.project, self.project, python, sandbox_path),
                         ("./run.sh", False))
        with self.assertRaises(W.Problem) as missing:
            sandbox._resolve_command("modot-fixture-missing-program.exe", self.project, self.project, python, sandbox_path)
        self.assertEqual(missing.exception.code, "command_not_found")
        outside = self.root / "modot-fixture-host-only.exe"
        outside.write_bytes(b"fixture")
        with patch("loop.safe_executor.shutil.which", return_value=str(outside)):
            with self.assertRaises(W.Problem) as unsupported:
                sandbox._resolve_command("modot-fixture-host-only.exe", self.project, self.project, python, sandbox_path)
        self.assertEqual(unsupported.exception.code, "unsupported_runtime")
        with self.assertRaises(W.Problem) as outside_abs:
            sandbox._resolve_command(str(outside), self.project, self.project, python, sandbox_path)
        self.assertEqual(outside_abs.exception.code, "unsupported_runtime")


if __name__ == "__main__":
    unittest.main()
