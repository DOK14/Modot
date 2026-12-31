"""Real PTY tests. All commands run in a disposable host workspace."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from loop import permissions, runtime, workbench as work


@unittest.skipUnless(os.name == "posix", "requires a POSIX controlling terminal")
class Terminal(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Modot 终端 ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "项目 #1"
        self.project.mkdir()
        env = patch.dict(os.environ, HARNESS_DATA=str(self.root / "data"))
        env.start()
        self.addCleanup(env.stop)
        self.w = work.register(str(self.project))
        self.assertTrue(work.capability(self.w)["capabilities"]["pty"])
        permissions.change_preset(dict(mode="full", confirm=True,
                                       expectedRevision=permissions.profile()["revision"]))

    def until(self, predicate):
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if predicate():
                return
            time.sleep(.025)
        self.fail("Timed out: " + str(predicate))

    def start(self, argv, **kwargs):
        record = work.launch(self.w, argv, "terminal", **kwargs)
        key = record["id"]

        def close():
            if key in work._processes:
                work.stop_process(key)
            self.until(lambda: key not in work._processes)

        self.addCleanup(close)
        return key

    def test_terminal_strips_harness_env_applies_extra_env_and_honors_subdirectory(self):
        sub = self.project / "nested"
        sub.mkdir()
        code = (
            "import os, pathlib\n"
            "print('CWD=' + str(pathlib.Path.cwd().resolve()))\n"
            "print('HAS_HARNESS=' + str(any(k.upper().startswith('HARNESS_') for k in os.environ)))\n"
            "print('CUSTOM=' + os.environ.get('MODOT_CUSTOM_TEST', ''))\n"
        )
        key = self.start([sys.executable, "-B", "-c", code], working_directory="nested",
                         extra_env={"MODOT_CUSTOM_TEST": "v114-ok"})
        self.until(lambda: key not in work._processes)
        text = work.process_output(key)["text"]
        self.assertIn("CWD=" + str(sub.resolve()), text)
        self.assertIn("HAS_HARNESS=False", text)
        self.assertIn("CUSTOM=v114-ok", text)

    def test_real_tty_utf8_resize_exit_and_tail(self):
        code = (
            "import os,sys\n"
            "assert all(os.isatty(i) for i in range(3))\n"
            "assert os.tcgetpgrp(0) == os.getpgrp()\n"
            "print('ready', flush=True)\n"
            "line=input()\n"
            "assert os.get_terminal_size() == (115, 37)\n"
            "print('尾段_'+line,flush=True)\n"
            "sys.exit(7)"
        )
        key = self.start([sys.executable, "-B", "-c", code])
        self.until(lambda: "ready" in work.process_output(key)["text"])
        for action, body in [("resize", {"rows":37, "cols":115}), ("input", {"text":"收到了🙂\r"})]:
            status, result = work.handle("POST", f"/api/v2/processes/{key}/{action}", {}, body, None)
            self.assertEqual(status, 200, result)
        self.until(lambda: key not in work._processes)
        result = work.process_output(key)
        self.assertIn("尾段_收到了🙂", result["text"])
        self.assertEqual(result["process"]["exitCode"], 7)

    def test_background_job_stops_with_terminal_not_adjacent_shell(self):
        other = self.start(["/bin/sh"])
        key = self.start(["/bin/sh"])
        work._processes[key].write("sleep 120 & echo $! > bg.pid\r")
        pidfile = self.project / "bg.pid"
        self.until(lambda: pidfile.exists() and pidfile.read_text().strip())
        pid = int(pidfile.read_text())
        self.assertEqual(os.getsid(pid), work.process_record(key)["pid"])
        work.stop_process(key)
        self.until(lambda: key not in work._processes and runtime.identity(pid) is None)
        self.assertEqual(work.process_record(key)["state"], "interrupted")
        work._processes[other].write("printf 'still_%s\\n' alive\r")
        self.until(lambda: "still_alive" in work.process_output(other)["text"])

    def test_owner_loss_reaps_running_command(self):
        # Simulate losing just the test service, without closing the PTY first.
        script = (
            "from loop.posix_terminal import PosixTerminal\n"
            "import sys,os,time\n"
            "p=PosixTerminal(['/bin/sh'],sys.argv[1],os.environ,24,80)\n"
            "p.start()\n"
            "p.write('echo $$ > shell.pid; sleep 120 & echo $! > bg.pid; wait\\r')\n"
            "time.sleep(30)"
        )
        with subprocess.Popen([sys.executable, "-B", "-c", script, str(self.project)],
                              cwd=Path(__file__).resolve().parents[1]) as owner:
            try:
                files = [self.project / f"{name}.pid" for name in ("shell","bg")]
                self.until(lambda: all(f.exists() and f.read_text().strip() for f in files))
                shell, job = [int(f.read_text()) for f in files]
                leader = os.getsid(shell)
                self.assertEqual(os.getsid(job), leader)
            finally:
                owner.send_signal(signal.SIGKILL)
        self.until(lambda: all(runtime.identity(p) is None for p in (leader, shell, job)))
