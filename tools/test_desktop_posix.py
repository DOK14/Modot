"""POSIX desktop tests. Only a temporary data directory and child PIDs are used."""
import ctypes
import errno
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from loop import runtime

ROOT = Path(__file__).resolve().parents[1]
ENTRY = str(ROOT / "bin" / "owned-process.py")


class DarwinIdentity(unittest.TestCase):
    def test_proc_bsdinfo_layout_and_exit_cases(self):
        # Independent Darwin arm64 ABI offsets from xnu/bsd/sys/proc_info.h.
        class Lib:
            pass

        lib = Lib()
        record = bytearray(136)

        def info(pid, flavor, arg, data, size):
            self.assertEqual((pid, flavor, arg, size), (456, 3, 0, 136))
            ctypes.memmove(data, bytes(record), len(record))
            return len(record)

        lib.proc_pidinfo = info
        runtime._darwin_pidinfo.cache_clear()
        self.addCleanup(runtime._darwin_pidinfo.cache_clear)
        with patch.object(ctypes, "CDLL", return_value=lib):
            struct.pack_into("<I", record, 12, 456)
            struct.pack_into("<QQ", record, 120, 123, 4)
            self.assertEqual(runtime._darwin_identity(456), "123000004")
            struct.pack_into("<Q", record, 128, 5)
            self.assertEqual(runtime._darwin_identity(456), "123000005")
            struct.pack_into("<I", record, 4, 5)
            self.assertIsNone(runtime._darwin_identity(456))
            del record[80:]
            self.assertEqual(runtime._darwin_identity(456), "unknown")
            for error, expected in [(errno.EPERM, None), (errno.ESRCH, None), (errno.EINVAL, "unknown")]:
                def failure(*args):
                    ctypes.set_errno(error)
                    return 0

                lib.proc_pidinfo = failure
                runtime._darwin_pidinfo.cache_clear()
                self.assertEqual(runtime._darwin_identity(456), expected)


@unittest.skipUnless(os.name == "posix", "requires POSIX sessions")
class DesktopService(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="Modot 桌面 ")
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "PYTHON"))}
        self.env.update(HARNESS_APP=str(ROOT), HARNESS_DATA=str(self.data))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.address = "http://127.0.0.1:%d" % s.getsockname()[1]
            self.start = [sys.executable, "-I", "-B", ENTRY, "--server", "--port",
                          str(s.getsockname()[1]), "--owner-pid"]

    def until(self, check):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.05)
        self.fail("desktop did not reach expected state: " + check.__name__)

    def launch(self):
        process = subprocess.Popen(
            [*self.start, str(os.getpid())], cwd=ROOT, env=self.env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        self.addCleanup(process.communicate, b"stop\n", timeout=10)
        line = process.stdout.readline().decode()
        self.assertTrue(line.startswith("HARNESS_OWNERSHIP "), line)
        owner = json.loads(line.split(" ", 1)[1])
        self.assertEqual(owner["family"], "posix_session")
        self.assertEqual(runtime.identity(process.pid), owner["controllerIdentity"])
        member = owner["memberPid"]
        self.assertEqual(os.getsid(member), member)
        self.assertNotEqual(os.getpgrp(), member)
        self.assertEqual(runtime.identity(member), owner["memberIdentity"])
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        health = self.address + "/api/health?full=1"

        def listening():
            try:
                with opener.open(self.address + "/api/health", timeout=1) as response:
                    return response.status == 200
            except urllib.error.URLError:
                return False

        self.until(listening)
        with self.assertRaises(urllib.error.HTTPError) as rejected:
            opener.open(health, timeout=2)
        with rejected.exception as error:
            self.assertEqual(error.code, 401)
        token = (self.data / "api-token").read_text().strip()
        req = urllib.request.Request(health, headers={"X-Harness-Token": token})
        with opener.open(req, timeout=5) as response:
            self.assertEqual(Path(json.load(response)["paths"]["data"]).resolve(), self.data.resolve())
        return process, member

    def test_owner_pipe_close_stops_only_its_server(self):
        controller, member = self.launch()
        controller.stdin.close()
        controller.stdin = None
        self.assertEqual(controller.wait(10), 0)
        self.assertIsNone(runtime.identity(member))
        receipt = next((self.data / "runs/desktop-owners").glob("*/exit.json"))
        self.assertTrue(json.loads(receipt.read_text())["familyTerminationConfirmed"])

    def test_controller_crash_closes_member(self):
        controller, member = self.launch()
        controller.kill()
        self.assertEqual(controller.wait(10), -signal.SIGKILL)
        self.until(lambda: runtime.identity(member) is None)

    def test_wrong_owner_and_command_config_are_not_released(self):
        cfg = self.data / "command.json"
        cfg.write_text(json.dumps({"mode": "command"}))
        for args in [[*self.start, "1"], [sys.executable, "-I", "-B", ENTRY, "--config", str(cfg)]]:
            result = subprocess.run(args, cwd=ROOT, env=self.env, capture_output=True, timeout=8)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn(b"HARNESS_OWNERSHIP", result.stdout)
        self.assertFalse(list(self.data.rglob("ownership.json")))


class V114PosixAdaptation(unittest.TestCase):
    def test_adaptive_stream_decoder_flushes_utf8_immediately_without_fallbacks(self):
        from loop import workbench as W

        dec = W._AdaptiveStreamDecoder()
        dec._fallbacks = ()
        # Non-newline UTF-8 progress text must flush immediately when no GBK fallback exists.
        chunk = "进度：完成".encode("utf-8")
        first, second = chunk[:-1], chunk[-1:]
        self.assertEqual(dec.decode(first), "进度：完")
        self.assertEqual(dec.decode(second), "成")
        self.assertEqual(dec.decode(b"", final=True), "")

    @unittest.skipUnless(os.name == "posix", "POSIX local atomic write and Computer Use fallback")
    def test_desktop_computer_use_modules_import_and_refuse_on_posix(self):
        from loop import desktop_backend, desktop_coop, desktop_cursor, desktop_ocr, desktop_tools

        self.assertFalse(desktop_backend.HostDesktopBackend().available())
        self.assertEqual(desktop_coop.capture_window_live_frame(1)["errorCode"], "unsupported_os")
        self.assertFalse(desktop_cursor.restore_system_cursors())
        self.assertFalse(desktop_ocr.IS_WINDOWS)
        self.assertTrue(callable(desktop_tools.route))

    @unittest.skipUnless(os.name == "posix", "POSIX atomic CAS local file write")
    def test_local_file_access_posix_atomic_cas_and_conflict(self):
        from loop import local_file_access as L, workbench as W

        with tempfile.TemporaryDirectory(prefix="modot-local-cas-") as td:
            root = Path(td).resolve()
            target = root / "note.txt"
            L._write_posix(target, b"v1\n", None, W.LIMIT)
            self.assertEqual(target.read_bytes(), b"v1\n")
            rev1 = W.digest(b"v1\n")
            with self.assertRaises(W.Problem) as dup:
                L._write_posix(target, b"dup\n", None, W.LIMIT)
            self.assertEqual(dup.exception.code, "file_exists")
            L._write_posix(target, b"v2\n", rev1, W.LIMIT)
            self.assertEqual(target.read_bytes(), b"v2\n")
            with self.assertRaises(W.Problem) as stale:
                L._write_posix(target, b"v3\n", rev1, W.LIMIT)
            self.assertEqual(stale.exception.code, "revision_conflict")
            self.assertEqual(target.read_bytes(), b"v2\n")
            link = root / "link.txt"
            link.symlink_to(target)
            with self.assertRaises(W.Problem):
                L._write_posix(link, b"bad\n", W.digest(b"v2\n"), W.LIMIT)
            self.assertEqual(target.read_bytes(), b"v2\n")


if __name__ == "__main__":
    unittest.main()
