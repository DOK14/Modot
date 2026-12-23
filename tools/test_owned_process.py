"""Real owned process families stop without signalling a recovered PID."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from tools.test_conversations import ConversationFixture
from loop import runtime as R, workbench as W


@unittest.skipUnless(os.name == "nt", "first owned-family release targets Windows")
class OwnedProcessTests(ConversationFixture, unittest.TestCase):
    def test_registration_failure_closes_started_family(self):
        from unittest.mock import patch
        from loop import process_family, safe_executor, sandbox_lifecycle
        from loop.windows_paths import io_path

        code = self.root / "code"
        code.mkdir()
        script = code / "main.py"
        script.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "marker = Path('spawned.json')\n"
            "temporary = marker.with_suffix('.tmp')\n"
            "temporary.write_text(json.dumps({'parent': os.getpid(), 'child': child.pid}), encoding='utf-8')\n"
            "temporary.replace(marker)\n"
            "time.sleep(60)\n",
            encoding="utf8",
        )
        ws = W.register(str(code))
        original = W.atomic_json
        start = safe_executor.start
        process = None
        record = None
        births = {}

        def start_observed(*args, **kwargs):
            nonlocal process
            process = start(*args, **kwargs)
            return process

        def fail_record(path, value):
            nonlocal record
            if not value.get("id") or Path(path) != W.record_path(value["id"]):
                return original(path, value)
            record = Path(path)
            self.assertEqual(value["isolation"], "appcontainer-task-copy")
            marker = io_path(Path(value["executionEnvironment"]["cwd"]) / "spawned.json")
            deadline = time.monotonic() + 8
            while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(marker.exists(), "sandbox command did not report the parent and child PIDs")
            reported = json.loads(marker.read_text(encoding="utf-8"))
            self.assertNotEqual(reported["parent"], reported["child"])
            for pid in (value["pid"], reported["parent"], reported["child"]):
                birth = R.identity(pid)
                self.assertNotIn(birth, (None, "unknown"), f"PID {pid} was not confirmed running")
                births[pid] = birth
            raise OSError("fixture: process record disk failure")

        with patch.object(safe_executor, "start", side_effect=start_observed), \
                patch.object(W, "atomic_json", side_effect=fail_record):
            with self.assertRaisesRegex(OSError, "disk failure"):
                W.launch(ws, [sys.executable, str(script)], force_isolated=True)
        deadline = time.monotonic() + 5
        while any(R.identity(pid) == birth for pid, birth in births.items()) and time.monotonic() < deadline:
            time.sleep(0.02)
        for pid, birth in births.items():
            self.assertNotIn(R.identity(pid), (birth, "unknown"), f"PID {pid} did not exit")
        self.assertIsNone(process.family.handle)
        self.assertTrue(process_family.job_quiet(sandbox_lifecycle.job_name(process.name)))
        self.assertFalse(io_path(record).exists())
        self.assertNotIn(record.stem, W._processes)

    def launch(self, linger):
        script = self.root / "program.py"
        marker, child_file = self.root / "ready", self.root / "child.json"
        script.write_text(
            "import subprocess,sys,time,json\nfrom pathlib import Path\np=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'])\nPath("
            + repr(str(child_file))
            + ").write_text(json.dumps({'pid':p.pid}))\nPath("
            + repr(str(marker))
            + ").write_text('ready')\ntime.sleep("
            + str(60 if linger else 0.3)
            + ")\n",
            encoding="utf8",
        )
        cfg = dict(
            mode="command",
            argv=[sys.executable, str(script)],
            cwd=str(self.root),
            tty=False,
            nonce="test-owner-nonce",
            stopFile=str(self.root / "stop.json"),
            readyFile=str(self.root / "ownership.json"),
            exitFile=str(self.root / "exit.json"),
            ownerPid=os.getpid(),
            ownerIdentity=R.identity(os.getpid()),
        )
        config = self.root / "command.json"
        W.atomic_json(config, cfg)
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(__file__).resolve().parents[1] / "bin/owned-process.py"),
                "--config",
                str(config),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=0x08000000,
        )

        def cleanup():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=10)
            process.stdin.close()
            process.stdout.close()

        self.addCleanup(cleanup)
        until = time.monotonic() + 8
        while (
            not marker.exists() and process.poll() is None and time.monotonic() < until
        ):
            time.sleep(0.05)
        self.assertTrue(
            marker.exists(),
            "controller did not launch actual command: "
            + (
                process.stdout.read(4000).decode("utf8", "replace")
                if process.poll() is not None
                else "still waiting"
            ),
        )
        child = json.loads(child_file.read_text())["pid"]
        return process, cfg, child, R.identity(child)

    def test_cooperative_stop_terminates_all_family_members(self):
        process, cfg, child, birth = self.launch(True)
        W.atomic_json(cfg["stopFile"], dict(nonce=cfg["nonce"], stop=True))
        self.assertEqual(process.wait(timeout=10), 125)
        self.assertNotEqual(R.identity(child), birth)
        self.assertTrue(W.read(cfg["exitFile"])["familyTerminationConfirmed"])

    def test_normal_exit_preserves_code_and_ends_orphan_descendants(self):
        process, cfg, child, birth = self.launch(False)
        self.assertEqual(process.wait(timeout=10), 0)
        self.assertNotEqual(R.identity(child), birth)

    def test_controller_crash_closes_job_without_recovering_pid(self):
        process, cfg, child, birth = self.launch(True)
        process.kill()  # original Popen handle, never a looked-up PID
        process.wait(timeout=5)
        until = time.monotonic() + 5
        while R.identity(child) == birth and time.monotonic() < until:
            time.sleep(0.05)
        self.assertNotEqual(R.identity(child), birth)

    def test_server_owner_crash_terminates_member_and_attached_tree(self):
        """Force-killing the Electron-like owner kills controller, server, and attached sibling+grandchild."""
        import socket

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        parent_script = self.root / "fake_electron_parent.py"
        sibling_script = self.root / "fake_lsp_sibling.py"
        report_file = self.root / "tree_report.json"
        sibling_file = self.root / "sibling_report.json"
        owned_script = str(Path(__file__).resolve().parents[1] / "bin/owned-process.py")

        sibling_script.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "grand = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], creationflags=0x08000000)\n"
            f"Path({str(sibling_file)!r}).write_text(json.dumps({{'sibling': os.getpid(), 'grandchild': grand.pid}}), encoding='utf8')\n"
            "time.sleep(60)\n",
            encoding="utf8",
        )
        parent_script.write_text(
            "import json, os, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "env = dict(os.environ)\n"
            f"env['HARNESS_DATA'] = {str(self.root)!r}\n"
            f"ctrl = subprocess.Popen([sys.executable, '-I', {owned_script!r}, '--server', '--port', {str(port)!r}, '--owner-pid', str(os.getpid())], "
            "stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env, creationflags=0x08000000)\n"
            "ownership = None\n"
            "deadline = time.monotonic() + 10\n"
            "while time.monotonic() < deadline:\n"
            "    line = ctrl.stdout.readline()\n"
            "    if not line:\n"
            "        break\n"
            "    if line.startswith('HARNESS_OWNERSHIP '):\n"
            "        ownership = json.loads(line[len('HARNESS_OWNERSHIP '):])\n"
            "        break\n"
            "if not ownership:\n"
            "    raise SystemExit(2)\n"
            f"sib = subprocess.Popen([sys.executable, {str(sibling_script)!r}], creationflags=0x08000000)\n"
            "ctrl.stdin.write(f'attach {sib.pid}\\n')\n"
            "ctrl.stdin.flush()\n"
            f"sfile = Path({str(sibling_file)!r})\n"
            "while not sfile.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "sinfo = json.loads(sfile.read_text(encoding='utf8'))\n"
            f"Path({str(report_file)!r}).write_text(json.dumps({{'parent': os.getpid(), 'controller': ctrl.pid, 'member': ownership['memberPid'], 'sibling': sinfo['sibling'], 'grandchild': sinfo['grandchild']}}), encoding='utf8')\n"
            "time.sleep(60)\n",
            encoding="utf8",
        )
        parent = subprocess.Popen(
            [sys.executable, str(parent_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=0x08000000,
        )

        def cleanup():
            if parent.poll() is None:
                parent.kill()
            parent.wait(timeout=10)
            parent.stdout.close()

        self.addCleanup(cleanup)
        until = time.monotonic() + 12
        while not report_file.exists() and parent.poll() is None and time.monotonic() < until:
            time.sleep(0.05)
        self.assertTrue(
            report_file.exists(),
            "parent fixture failed: "
            + (parent.stdout.read(4000).decode("utf8", "replace") if parent.poll() is not None else "timeout"),
        )
        pids = json.loads(report_file.read_text(encoding="utf8"))
        # Give controller a moment to process the attach command before killing parent.
        time.sleep(0.25)
        births = {name: (pid, R.identity(pid)) for name, pid in pids.items()}
        for name, (pid, birth) in births.items():
            self.assertNotIn(birth, (None, "unknown"), f"{name} PID {pid} was not alive before kill")

        # Simulate Task Manager End Task (TerminateProcess) on the parent Electron process.
        parent.kill()
        parent.wait(timeout=5)

        until = time.monotonic() + 6
        while (
            any(R.identity(pid) == birth for name, (pid, birth) in births.items() if name != "parent")
            and time.monotonic() < until
        ):
            time.sleep(0.05)
        for name, (pid, birth) in births.items():
            self.assertNotEqual(R.identity(pid), birth, f"{name} PID {pid} survived parent crash")

    def test_assign_pid_rejects_unrelated_parent(self):
        from loop.process_family import Family

        anchor = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=0x08000000)
        unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], creationflags=0x08000000)
        family = None
        try:
            family = Family(anchor)
            # Passing a mismatched expected_parent must refuse to attach unrelated into the job.
            self.assertFalse(family.assign_pid(unrelated.pid, expected_parent=anchor.pid))
            self.assertTrue(family.assign_pid(unrelated.pid, expected_parent=os.getpid()))
        finally:
            if family:
                family.close()
            for p in (anchor, unrelated):
                if p.poll() is None:
                    p.kill()
                p.wait(timeout=5)
