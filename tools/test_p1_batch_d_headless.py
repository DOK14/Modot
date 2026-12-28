"""Comprehensive regression and empirical parity tests for Batch D (P1-16 & P1-17).

Covers:
- P1-16: Ready-file ownership (`instanceId`) and short-lived cross-process path locking across
  hot-swap A->B, deterministic 2-process interleaving, startup failure safety, corrupted/missing/
  re-owned files, independent paths, `--port 0`, normal lifecycle, and parent-PID exit.
- P1-17: Early parent identity binding, startup/pre-ready/around-ready/mid-task parent exit vs
  normal lifecycle control parity (full-access owned-process Job Object + AppContainer isolated
  checks + grandchildren + owned subtasks/delegations/imports/check_sessions/project_processes/
  debuggers/conversation_recovery/PROCS), simultaneous lifecycle race, re-entrant/idempotent
  shutdown without deadlock or double-settlement, simulated PID reuse non-kill safety, and
  standalone execution without `--parent-pid`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bin import server as sv
from loop import filelock, runtime as RT


def _find_bundled_git() -> str:
    env_git = (os.environ.get("HARNESS_GIT") or "").strip()
    if env_git and Path(env_git).is_file():
        return env_git
    py_dir = Path(sys.executable).resolve().parent
    for rel in (
        py_dir.parent / "git" / "cmd" / "git.exe",
        py_dir.parent / "git" / "bin" / "git.exe",
    ):
        if rel.is_file():
            return str(rel)
    return ""


def _clean_subprocess_env(**overrides: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("HARNESS_", "MODOT_"))
    }
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    git_exe = _find_bundled_git()
    if git_exe:
        env["HARNESS_GIT"] = git_exe
    py_root = Path(sys.executable).resolve().parent
    if (py_root / "python.exe").is_file() and (py_root / "Lib" / "os.py").is_file():
        env["HARNESS_SANDBOX_PYTHON_ROOT"] = str(py_root)
    env.update(overrides)
    return env


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-Harness-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"raw": raw}
        return int(err.code), payload


def _stop_proc(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


def _terminate_verified_pid(pid: int | None, expected_identity: str | None) -> None:
    """Only terminate a test-created process when its creation identity still matches."""
    if not pid or not expected_identity or expected_identity == "unknown":
        return
    if RT.identity(pid) != expected_identity:
        return
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x0001 | 0x1000, False, int(pid))
        if handle:
            try:
                if RT.identity(pid) == expected_identity:
                    k32.TerminateProcess(handle, 1)
            finally:
                k32.CloseHandle(handle)
    else:
        import signal

        if RT.identity(pid) == expected_identity:
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass


def _wait_ready(
    ready_path: Path,
    proc: subprocess.Popen,
    *,
    expected_pid: int | None = None,
    not_instance: str | None = None,
    timeout: float = 20.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate(timeout=5)
            raise AssertionError(
                f"server exited early rc={proc.returncode}\nstdout={out[-400:]}\nstderr={err[-400:]}"
            )
        if ready_path.is_file():
            try:
                raw = filelock.read_text(ready_path)
                data = json.loads(raw)
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                pid_ok = expected_pid is None or data.get("pid") == expected_pid
                inst_ok = not_instance is None or data.get("instanceId") != not_instance
                if pid_ok and inst_ok:
                    return data
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for ready file {ready_path.name}")


def _spawn_headless(
    data_dir: Path,
    ready_file: Path | None,
    *,
    port: int = 0,
    parent_pid: int = 0,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen:
    argv = [
        sys.executable,
        str(ROOT / "bin" / "server.py"),
        "--headless",
        "--data-dir",
        str(data_dir),
        "--port",
        str(port),
    ]
    if ready_file is not None:
        argv += ["--ready-file", str(ready_file)]
    if parent_pid > 0:
        argv += ["--parent-pid", str(parent_pid)]
    return subprocess.Popen(
        argv,
        cwd=str(ROOT),
        env=_clean_subprocess_env(**(extra_env or {})),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _spawn_sleeper(seconds: int = 120) -> tuple[subprocess.Popen, str | None]:
    proc = subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({int(seconds)})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc, RT.identity(proc.pid)


class P116ReadyFileOwnershipTests(unittest.TestCase):
    def test_failed_serve_transition_undoes_only_its_own_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "ready.json"
            original = {"instanceId": "A", "port": 1234}
            sv._write_ready_file(shared, original)
            for predecessor in (original, None):
                if predecessor is None:
                    self.assertTrue(sv._cleanup_ready_file(shared, "A"))
                path = sv._write_ready_file(shared, {"instanceId": "B"}, enter_service=lambda: False)
                self.assertIsNone(path)
                actual = json.loads(shared.read_text(encoding="utf-8")) if shared.exists() else None
                self.assertEqual(actual, predecessor)

    def test_failed_transition_preserves_error_and_external_ready_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "ready.json"
            for external in (None, "{", "[]", '{"instanceId": "C"}'):
                with self.subTest(external=external):
                    sv._write_ready_file(shared, {"instanceId": "A"})

                    def failed_start():
                        if external is None:
                            shared.unlink()
                        else:
                            shared.write_text(external, encoding="utf-8")
                        raise RuntimeError("startup failed")

                    with self.assertRaisesRegex(RuntimeError, "startup failed"):
                        sv._write_ready_file(shared, {"instanceId": "B"}, enter_service=failed_start)
                    self.assertEqual(shared.read_text(encoding="utf-8") if shared.exists() else None, external)

    def test_failed_transition_does_not_restore_dead_predecessor(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared = Path(tmp) / "ready.json"
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait(timeout=10)
            sv._write_ready_file(shared, {"instanceId": "A", "pid": proc.pid})
            self.assertIsNone(sv._write_ready_file(shared, {"instanceId": "B"}, enter_service=lambda: False))
            self.assertFalse(shared.exists())

    def test_parent_exit_during_ready_flush_preserves_healthy_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "ready.json"
            a = _spawn_headless(root / "A", shared)
            host = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
            b = c = None
            try:
                first = _wait_ready(shared, a, expected_pid=a.pid)
                script = f"""
import sys, os, time, threading
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server
root = Path({str(root)!r})
real_fsync = os.fsync
def hold(fd):
    real_fsync(fd)
    if threading.current_thread() is threading.main_thread() and list(root.glob('.ready-*.tmp')):
        (root / 'flushing').touch()
        end = time.monotonic() + 10
        while not server._is_shutting_down() and time.monotonic() < end:
            time.sleep(.02)
        assert server._is_shutting_down()
os.fsync = hold
sys.exit(server.main(['--headless', '--port', '0', '--data-dir', str(root / 'B'),
                      '--parent-pid', '{host.pid}', '--ready-file', str(root / 'ready.json')]))
"""
                b = subprocess.Popen([sys.executable, "-B", "-c", script], cwd=ROOT, env=_clean_subprocess_env())
                end = time.monotonic() + 15
                while not (root / "flushing").exists() and b.poll() is None and time.monotonic() < end:
                    time.sleep(.02)
                self.assertTrue((root / "flushing").exists())
                host.stdin.close()
                host.wait(timeout=5)
                self.assertEqual(b.wait(timeout=20), 0)
                self.assertEqual(_http_json("GET", first["baseUrl"] + "/api/health")[0], 200)
                self.assertTrue(shared.is_file())
                self.assertEqual(json.loads(shared.read_text(encoding="utf-8")), first)
                c = _spawn_headless(root / "C", shared)
                third = _wait_ready(shared, c, expected_pid=c.pid)
                for proc, ready in ((a, first), (c, third)):
                    token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()
                    code, _ = _http_json("POST", ready["baseUrl"] + "/api/v2/lifecycle", token=token,
                                         body={"confirm": True, "shutdownServer": True})
                    self.assertEqual(code, 200)
                    self.assertEqual(proc.wait(timeout=20), 0)
                    if proc is a:
                        self.assertEqual(json.loads(shared.read_text(encoding="utf-8")), third)
                self.assertFalse(shared.exists())
            finally:
                for proc in (b, host, c, a):
                    _stop_proc(proc)

    def test_hot_switch_a_to_b_preserves_b_ready_file_until_b_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shared_ready = base / "shared-ready.json"
            proc_a = _spawn_headless(base / "dataA", shared_ready, port=0)
            self.addCleanup(_stop_proc, proc_a)
            ready_a = _wait_ready(shared_ready, proc_a, expected_pid=proc_a.pid)
            tok_a = Path(ready_a["tokenPath"]).read_text(encoding="utf-8").strip()
            self.assertNotIn(tok_a, shared_ready.read_text(encoding="utf-8"))

            # Lock must NOT be held across server lifetime.
            lock_path = sv._ready_file_lock_path(shared_ready)
            with filelock.FileLock(lock_path, timeout=0):
                pass

            proc_b = _spawn_headless(base / "dataB", shared_ready, port=0)
            self.addCleanup(_stop_proc, proc_b)
            ready_b = _wait_ready(
                shared_ready,
                proc_b,
                expected_pid=proc_b.pid,
                not_instance=ready_a["instanceId"],
            )
            tok_b = Path(ready_b["tokenPath"]).read_text(encoding="utf-8").strip()
            self.assertNotIn(tok_b, shared_ready.read_text(encoding="utf-8"))
            self.assertNotEqual(ready_a["port"], ready_b["port"])

            # Both A and B must be healthy before A shuts down.
            code_a, health_a = _http_json("GET", f"{ready_a['baseUrl']}/api/health")
            code_b, health_b = _http_json("GET", f"{ready_b['baseUrl']}/api/health")
            self.assertEqual((code_a, health_a.get("ok")), (200, True))
            self.assertEqual((code_b, health_b.get("ok")), (200, True))

            # Shut down A via A's retained baseUrl.
            code_shut_a, reply_a = _http_json(
                "POST",
                f"{ready_a['baseUrl']}/api/v2/lifecycle",
                token=tok_a,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code_shut_a, 200, reply_a)
            self.assertIs(reply_a.get("serverShuttingDown"), True)
            self.assertEqual(proc_a.wait(timeout=15), 0)

            # Shared ready file must STILL point to healthy B with intact protocol fields.
            self.assertTrue(shared_ready.is_file(), "A exit deleted B's ready file")
            after_a = json.loads(shared_ready.read_text(encoding="utf-8"))
            self.assertEqual(after_a["pid"], proc_b.pid)
            self.assertEqual(after_a["port"], ready_b["port"])
            self.assertEqual(after_a["baseUrl"], ready_b["baseUrl"])
            self.assertEqual(after_a["instanceId"], ready_b["instanceId"])
            self.assertEqual(after_a["protocol"], "v2")
            self.assertIs(after_a["headless"], True)
            code_b2, health_b2 = _http_json("GET", f"{ready_b['baseUrl']}/api/health")
            self.assertEqual((code_b2, health_b2.get("ok")), (200, True))

            # Now B shuts down cleanly and removes its own ready file.
            code_shut_b, reply_b = _http_json(
                "POST",
                f"{ready_b['baseUrl']}/api/v2/lifecycle",
                token=tok_b,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code_shut_b, 200, reply_b)
            self.assertEqual(proc_b.wait(timeout=15), 0)
            self.assertFalse(shared_ready.exists(), "B did not clean up its own ready file")

            # Lock must remain unlocked after both exits.
            with filelock.FileLock(lock_path, timeout=0):
                pass

    def test_hot_switch_parent_pid_exit_preserves_b_then_cleans_on_b_parent_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shared_ready = base / "shared-parent-ready.json"
            host_a, _ = _spawn_sleeper()
            host_b, _ = _spawn_sleeper()
            self.addCleanup(_stop_proc, host_a)
            self.addCleanup(_stop_proc, host_b)

            proc_a = _spawn_headless(base / "dataA", shared_ready, port=0, parent_pid=host_a.pid)
            self.addCleanup(_stop_proc, proc_a)
            ready_a = _wait_ready(shared_ready, proc_a, expected_pid=proc_a.pid)

            proc_b = _spawn_headless(base / "dataB", shared_ready, port=0, parent_pid=host_b.pid)
            self.addCleanup(_stop_proc, proc_b)
            ready_b = _wait_ready(
                shared_ready, proc_b, expected_pid=proc_b.pid, not_instance=ready_a["instanceId"]
            )

            host_a.terminate()
            host_a.wait(timeout=5)
            self.assertEqual(proc_a.wait(timeout=15), 0)
            self.assertTrue(shared_ready.is_file())
            self.assertEqual(json.loads(shared_ready.read_text(encoding="utf-8"))["instanceId"], ready_b["instanceId"])
            self.assertEqual(_http_json("GET", f"{ready_b['baseUrl']}/api/health")[0], 200)

            host_b.terminate()
            host_b.wait(timeout=5)
            self.assertEqual(proc_b.wait(timeout=15), 0)
            self.assertFalse(shared_ready.exists())

    def test_deterministic_two_process_interleaving_cleanup_vs_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shared = base / "interleaved-ready.json"
            inst_a = "instance-aaa-111"
            inst_b = "instance-bbb-222"

            # Order 1: A published; B holds cross-process lock & overwrites with B while A cleanup waits.
            sv._write_ready_file(shared, {"instanceId": inst_a, "pid": 1001, "port": 11111})
            lock_path = sv._ready_file_lock_path(shared)
            holder_ready = base / "holder_ready"
            holder_release = base / "holder_release"

            holder_code = f"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server as sv
from loop.filelock import FileLock
shared = Path({str(shared)!r})
lock_path = sv._ready_file_lock_path(shared)
with FileLock(lock_path, timeout=10):
    Path({str(holder_ready)!r}).write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not Path({str(holder_release)!r}).exists():
        time.sleep(0.02)
    shared.write_text(json.dumps({{"instanceId": {inst_b!r}, "pid": 2002, "port": 22222}}), encoding="utf-8")
"""
            cleanup_code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server as sv
removed = sv._cleanup_ready_file(Path({str(shared)!r}), {inst_a!r})
print("REMOVED=" + str(removed), flush=True)
"""
            p_hold = subprocess.Popen(
                [sys.executable, "-c", holder_code],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(_stop_proc, p_hold)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not holder_ready.exists():
                time.sleep(0.02)
            self.assertTrue(holder_ready.exists())

            # Start A cleanup in second OS process while lock is held by B's transaction.
            p_clean = subprocess.Popen(
                [sys.executable, "-c", cleanup_code],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(_stop_proc, p_clean)
            time.sleep(0.25)
            # Cleanup must still be blocked on the cross-process lock.
            self.assertIsNone(p_clean.poll(), "cleanup did not serialize on cross-process lock")

            holder_release.write_text("go", encoding="utf-8")
            self.assertEqual(p_hold.wait(timeout=10), 0)
            out_clean, err_clean = p_clean.communicate(timeout=10)
            self.assertEqual(p_clean.returncode, 0, err_clean)
            self.assertIn("REMOVED=False", out_clean)
            self.assertTrue(shared.is_file())
            self.assertEqual(json.loads(shared.read_text(encoding="utf-8"))["instanceId"], inst_b)

            # Order 2: A owns file & holds lock during cleanup while B publish waits in 2nd process -> B wins after A finishes.
            shared2 = base / "interleaved-ready-2.json"
            sv._write_ready_file(shared2, {"instanceId": inst_a, "pid": 1001, "port": 11111})
            c_ready = base / "c_ready"
            c_release = base / "c_release"
            cleanup_hold_code = f"""
import sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server as sv
from loop.filelock import FileLock
shared2 = Path({str(shared2)!r})
with FileLock(sv._ready_file_lock_path(shared2), timeout=10):
    Path({str(c_ready)!r}).write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not Path({str(c_release)!r}).exists():
        time.sleep(0.02)
    shared2.unlink(missing_ok=True)
"""
            publish_b_code = f"""
import sys
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server as sv
p = sv._write_ready_file(Path({str(shared2)!r}), {{"instanceId": {inst_b!r}, "pid": 3003, "port": 33333}})
print("PUBLISHED=" + str(bool(p)), flush=True)
"""
            p_ch = subprocess.Popen(
                [sys.executable, "-c", cleanup_hold_code],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(_stop_proc, p_ch)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not c_ready.exists():
                time.sleep(0.02)
            self.assertTrue(c_ready.exists())

            p_pub = subprocess.Popen(
                [sys.executable, "-c", publish_b_code],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.addCleanup(_stop_proc, p_pub)
            time.sleep(0.25)
            self.assertIsNone(p_pub.poll(), "publish did not serialize on cross-process lock")

            c_release.write_text("go", encoding="utf-8")
            self.assertEqual(p_ch.wait(timeout=10), 0)
            out_pub, err_pub = p_pub.communicate(timeout=10)
            self.assertEqual(p_pub.returncode, 0, err_pub)
            self.assertIn("PUBLISHED=True", out_pub)
            self.assertTrue(shared2.is_file())
            self.assertEqual(json.loads(shared2.read_text(encoding="utf-8"))["instanceId"], inst_b)
            with filelock.FileLock(sv._ready_file_lock_path(shared2), timeout=0):
                pass

    def test_startup_failure_does_not_harm_prior_ready_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shared = base / "shared-startup-fail.json"
            proc_a = _spawn_headless(base / "dataA", shared, port=0)
            self.addCleanup(_stop_proc, proc_a)
            ready_a = _wait_ready(shared, proc_a, expected_pid=proc_a.pid)
            tok_a = Path(ready_a["tokenPath"]).read_text(encoding="utf-8").strip()

            # Attempt 1: Startup fails due to occupied port.
            proc_fail = _spawn_headless(base / "dataFailPort", shared, port=ready_a["port"])
            self.addCleanup(_stop_proc, proc_fail)
            self.assertEqual(proc_fail.wait(timeout=15), 2)

            # Attempt 2: Startup aborts early due to already-dead parent PID.
            dead_host, _ = _spawn_sleeper()
            dead_pid = dead_host.pid
            dead_host.terminate()
            dead_host.wait(timeout=5)
            proc_dead_parent = _spawn_headless(
                base / "dataDeadParent", shared, port=0, parent_pid=dead_pid
            )
            self.addCleanup(_stop_proc, proc_dead_parent)
            self.assertEqual(proc_dead_parent.wait(timeout=15), 0)

            # Prior ready file and healthy instance A must be 100% untouched.
            self.assertTrue(shared.is_file())
            current = json.loads(shared.read_text(encoding="utf-8"))
            self.assertEqual(current["instanceId"], ready_a["instanceId"])
            self.assertEqual(current["pid"], proc_a.pid)
            self.assertEqual(_http_json("GET", f"{ready_a['baseUrl']}/api/health")[0], 200)

            # Clean shutdown of A removes ready file.
            code, _ = _http_json(
                "POST",
                f"{ready_a['baseUrl']}/api/v2/lifecycle",
                token=tok_a,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code, 200)
            self.assertEqual(proc_a.wait(timeout=15), 0)
            self.assertFalse(shared.exists())

    def test_missing_corrupted_reowned_and_deleted_parent_leave_no_stuck_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Missing file
            missing = base / "missing.json"
            self.assertFalse(sv._cleanup_ready_file(missing, "inst-1"))
            self.assertFalse(missing.exists())

            # Missing parent directory must not be recreated
            deleted_dir_ready = base / "gone-dir" / "ready.json"
            self.assertFalse(sv._cleanup_ready_file(deleted_dir_ready, "inst-1"))
            self.assertFalse(deleted_dir_ready.parent.exists())

            # Corrupted JSON left untouched
            corrupt = base / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            self.assertFalse(sv._cleanup_ready_file(corrupt, "inst-1"))
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{not valid json")
            with filelock.FileLock(sv._ready_file_lock_path(corrupt), timeout=0):
                pass

            # Re-owned JSON left untouched
            reowned = base / "reowned.json"
            sv._write_ready_file(reowned, {"instanceId": "inst-other", "pid": 9999})
            self.assertFalse(sv._cleanup_ready_file(reowned, "inst-1"))
            self.assertTrue(reowned.is_file())
            self.assertEqual(json.loads(reowned.read_text(encoding="utf-8"))["instanceId"], "inst-other")

            # Matching owner removes cleanly and leaves lock unlocked
            self.assertTrue(sv._cleanup_ready_file(reowned, "inst-other"))
            self.assertFalse(reowned.exists())
            with filelock.FileLock(sv._ready_file_lock_path(reowned), timeout=0):
                pass

    def test_independent_ready_paths_remain_isolated(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ready_a_path = base / "readyA.json"
            ready_b_path = base / "readyB.json"
            host_a, _ = _spawn_sleeper()
            self.addCleanup(_stop_proc, host_a)

            proc_a = _spawn_headless(base / "dataA", ready_a_path, port=0, parent_pid=host_a.pid)
            proc_b = _spawn_headless(base / "dataB", ready_b_path, port=0)
            self.addCleanup(_stop_proc, proc_a)
            self.addCleanup(_stop_proc, proc_b)

            ready_a = _wait_ready(ready_a_path, proc_a, expected_pid=proc_a.pid)
            ready_b = _wait_ready(ready_b_path, proc_b, expected_pid=proc_b.pid)
            tok_b = Path(ready_b["tokenPath"]).read_text(encoding="utf-8").strip()
            self.assertNotEqual(ready_a["port"], ready_b["port"])

            host_a.terminate()
            host_a.wait(timeout=5)
            self.assertEqual(proc_a.wait(timeout=15), 0)
            self.assertFalse(ready_a_path.exists())
            self.assertTrue(ready_b_path.is_file())
            self.assertEqual(_http_json("GET", f"{ready_b['baseUrl']}/api/health")[0], 200)

            code, _ = _http_json(
                "POST",
                f"{ready_b['baseUrl']}/api/v2/lifecycle",
                token=tok_b,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code, 200)
            self.assertEqual(proc_b.wait(timeout=15), 0)
            self.assertFalse(ready_b_path.exists())


class P117ParentExitLifecycleParityTests(unittest.TestCase):
    def test_timing_a_dead_parent_before_startup_never_publishes_ready_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ready_file = base / "dead-parent-ready.json"
            host, _ = _spawn_sleeper()
            dead_pid = host.pid
            host.terminate()
            host.wait(timeout=5)
            self.assertIsNone(RT.identity(dead_pid))

            proc = _spawn_headless(base / "data", ready_file, port=0, parent_pid=dead_pid)
            self.addCleanup(_stop_proc, proc)
            saw_ready = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if ready_file.exists():
                    saw_ready = True
                if proc.poll() is not None:
                    break
                time.sleep(0.01)
            self.assertEqual(proc.wait(timeout=5), 0)
            self.assertFalse(saw_ready, "Server published ready file despite dead parent")
            self.assertFalse(ready_file.exists())

    def test_timing_b_parent_dies_before_ready_publish_aborts_without_ready_or_serving(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ready_file = base / "race-ready.json"
            host, _ = _spawn_sleeper()
            self.addCleanup(_stop_proc, host)

            # Deterministic barrier: terminate host right as _write_ready_file enters before_publish.
            script = base / "mid_startup_kill.py"
            script.write_text(
                f"""import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT)!r})
from bin import server as sv

orig_write = sv._write_ready_file
host_pid = int(sys.argv[1])
def kill_before_publish(ready_path, payload, **kwargs):
    # Signal test harness to kill parent, then wait until parent is dead before running before_publish.
    Path({str(base / 'at_publish')!r}).write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not Path({str(base / 'parent_killed')!r}).exists():
        time.sleep(0.02)
    return orig_write(ready_path, payload, **kwargs)

sv._write_ready_file = kill_before_publish
rc = sv.main(["--headless", "--data-dir", {str(data_dir)!r}, "--port", "0", "--ready-file", {str(ready_file)!r}, "--parent-pid", str(host_pid)])
sys.exit(rc)
""",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [sys.executable, str(script), str(host.pid)],
                cwd=str(ROOT),
                env=_clean_subprocess_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.addCleanup(_stop_proc, proc)

            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and not (base / "at_publish").exists():
                if proc.poll() is not None:
                    out, err = proc.communicate(timeout=5)
                    self.fail(f"helper exited early rc={proc.returncode} err={err}")
                time.sleep(0.02)
            self.assertTrue((base / "at_publish").exists())

            host.terminate()
            host.wait(timeout=5)
            (base / "parent_killed").write_text("1", encoding="utf-8")

            self.assertEqual(proc.wait(timeout=15), 0)
            self.assertFalse(ready_file.exists(), "Ready file was published after parent died during publish")

    def test_timing_b_shutdown_rejects_new_mutating_work_with_503(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ready_file = base / "reject-ready.json"
            proc = _spawn_headless(base / "data", ready_file, port=0)
            self.addCleanup(_stop_proc, proc)
            ready = _wait_ready(ready_file, proc, expected_pid=proc.pid)
            token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()

            # Test in-process shutdown rejection gate on H.do_POST / do_DELETE deterministically.
            srv_sock = sv.WorkbenchHTTPServer(("127.0.0.1", 0), sv.H)
            self.addCleanup(srv_sock.server_close)
            srv_sock._shutting_down = True
            t = threading.Thread(target=srv_sock.serve_forever, daemon=True)
            t.start()
            self.addCleanup(srv_sock.shutdown)
            local_url = f"http://127.0.0.1:{srv_sock.server_address[1]}"
            with patch.object(sv, "TOKEN", "test-shut-token"):
                code_ws, reply_ws = _http_json(
                    "POST",
                    f"{local_url}/api/v2/workspaces",
                    token="test-shut-token",
                    body={"path": str(base)},
                )
                self.assertEqual(code_ws, 503)
                self.assertEqual(reply_ws.get("code"), "server_shutting_down")

                code_del, reply_del = _http_json(
                    "DELETE",
                    f"{local_url}/api/v2/host/mcp-servers/sample",
                    token="test-shut-token",
                )
                self.assertEqual(code_del, 503)
                self.assertEqual(reply_del.get("code"), "server_shutting_down")

                # Unauthenticated requests still get 401 before 503.
                code_unauth, _ = _http_json("POST", f"{local_url}/api/v2/workspaces", body={"path": str(base)})
                self.assertEqual(code_unauth, 401)

            # Shut down live server cleanly
            code_l, _ = _http_json(
                "POST",
                f"{ready['baseUrl']}/api/v2/lifecycle",
                token=token,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code_l, 200)
            self.assertEqual(proc.wait(timeout=15), 0)

    def _run_check_grandchild_scenario(self, mode: str, sandbox_mode: str) -> dict:
        """Launch a real headless server with a real check + grandchild + unrelated control process."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ws_dir = base / "workspace"
            ws_dir.mkdir(parents=True)
            ready_file = base / "ready.json"

            unrelated, unrelated_ident = _spawn_sleeper()
            host, _ = _spawn_sleeper()
            self.addCleanup(_stop_proc, unrelated)
            self.addCleanup(_stop_proc, host)

            proc = _spawn_headless(data_dir, ready_file, port=0, parent_pid=host.pid)
            self.addCleanup(_stop_proc, proc)

            ready = _wait_ready(ready_file, proc, expected_pid=proc.pid)
            token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()
            base_url = ready["baseUrl"]

            if sandbox_mode == "danger-full-access":
                code_g, g_perm = _http_json("GET", f"{base_url}/api/v2/permissions", token=token)
                self.assertEqual(code_g, 200, g_perm)
                rev = (g_perm.get("profile") or g_perm).get("revision", 1)
                code_p, p_res = _http_json(
                    "POST",
                    f"{base_url}/api/v2/permissions",
                    token=token,
                    body={"mode": "full", "confirm": True, "expectedRevision": rev},
                )
                self.assertEqual(code_p, 200, p_res)

            code_w, ws = _http_json(
                "POST", f"{base_url}/api/v2/workspaces", token=token, body={"path": str(ws_dir)}
            )
            self.assertEqual(code_w, 200, ws)
            wid = ws["id"]

            child_script = ws_dir / "workload.py"
            child_script.write_text(
                """import json, os, subprocess, sys, time
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
print("PIDS=" + json.dumps({"childPid": os.getpid(), "grandchildPid": gc.pid}), flush=True)
time.sleep(120)
""",
                encoding="utf-8",
            )

            argv = (
                [sys.executable, str(child_script)]
                if sandbox_mode == "danger-full-access"
                else ["python", "workload.py"]
            )
            code_chk, chk = _http_json(
                "POST",
                f"{base_url}/api/v2/workspaces/{wid}/checks",
                token=token,
                body={"argv": argv},
                timeout=30.0,
            )
            self.assertEqual(code_chk, 200, chk)
            check_id = chk["id"]
            ctrl_pid = chk.get("pid")
            ctrl_ident = chk.get("identity")

            child_pid = child_ident = gc_pid = gc_ident = None
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                _, out = _http_json("GET", f"{base_url}/api/v2/processes/{check_id}?after=0", token=token)
                text = out.get("text") or ""
                if "PIDS=" in text:
                    for line in text.splitlines():
                        if line.startswith("PIDS="):
                            pinfo = json.loads(line[5:])
                            child_pid = pinfo["childPid"]
                            gc_pid = pinfo["grandchildPid"]
                            child_ident = RT.identity(child_pid)
                            gc_ident = RT.identity(gc_pid)
                            break
                    break
                time.sleep(0.1)

            self.assertIsNotNone(child_pid, "workload did not report child PID")
            self.assertIsNotNone(gc_pid, "workload did not report grandchild PID")
            self.addCleanup(_terminate_verified_pid, ctrl_pid, ctrl_ident)
            self.addCleanup(_terminate_verified_pid, child_pid, child_ident)
            self.addCleanup(_terminate_verified_pid, gc_pid, gc_ident)

            self.assertEqual(RT.identity(ctrl_pid), ctrl_ident)
            self.assertEqual(RT.identity(child_pid), child_ident)
            self.assertEqual(RT.identity(gc_pid), gc_ident)

            race_errors: list[str] = []
            if mode == "lifecycle":
                code_l, reply_l = _http_json(
                    "POST",
                    f"{base_url}/api/v2/lifecycle",
                    token=token,
                    body={"confirm": True, "shutdownServer": True},
                    timeout=20.0,
                )
                self.assertEqual(code_l, 200, reply_l)
                self.assertIs(reply_l.get("ok"), True, reply_l)
                self.assertIs(reply_l.get("serverShuttingDown"), True)
            elif mode == "parent_kill":
                host.terminate()
                host.wait(timeout=5)
            elif mode == "race":
                def fire_lc():
                    try:
                        c, r = _http_json(
                            "POST",
                            f"{base_url}/api/v2/lifecycle",
                            token=token,
                            body={"confirm": True, "shutdownServer": True},
                            timeout=20.0,
                        )
                        if c not in (200, 503):
                            race_errors.append(f"unexpected status {c}: {r}")
                    except (urllib.error.URLError, ConnectionError, OSError):
                        # Server may close socket during simultaneous parent-exit shutdown.
                        pass

                t = threading.Thread(target=fire_lc)
                t.start()
                host.terminate()
                host.wait(timeout=5)
                t.join(timeout=15)
                self.assertFalse(t.is_alive(), "Simultaneous lifecycle thread deadlocked")
            else:
                raise ValueError(mode)

            rc = proc.wait(timeout=20)
            rec_path = data_dir / "runs" / "workbench" / "processes" / f"{check_id}.json"
            rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
            return {
                "rc": rc,
                "raceErrors": race_errors,
                "readyExists": ready_file.exists(),
                "controllerAlive": RT.identity(ctrl_pid) == ctrl_ident,
                "childAlive": RT.identity(child_pid) == child_ident,
                "grandchildAlive": RT.identity(gc_pid) == gc_ident,
                "unrelatedAlive": RT.identity(unrelated.pid) == unrelated_ident,
                "recordState": rec_data.get("state"),
                "exitCode": rec_data.get("exitCode"),
                "ownedFamily": chk.get("ownedFamily"),
                "isolation": chk.get("isolation"),
            }

    def test_timing_c_full_access_check_and_grandchild_lifecycle_vs_parent_kill_and_race(self):
        lc = self._run_check_grandchild_scenario("lifecycle", "danger-full-access")
        pk = self._run_check_grandchild_scenario("parent_kill", "danger-full-access")
        rc_race = self._run_check_grandchild_scenario("race", "danger-full-access")

        for label, res in (("lifecycle", lc), ("parent_kill", pk), ("race", rc_race)):
            with self.subTest(mode=label):
                self.assertEqual(res["rc"], 0, res)
                self.assertEqual(res["raceErrors"], [], res)
                self.assertFalse(res["readyExists"], res)
                self.assertFalse(res["controllerAlive"], res)
                self.assertFalse(res["childAlive"], res)
                self.assertFalse(res["grandchildAlive"], res)
                self.assertTrue(res["unrelatedAlive"], res)
                self.assertEqual(res["recordState"], "interrupted", res)
                self.assertEqual(res["exitCode"], 125, res)

    def test_timing_c_isolated_appcontainer_check_and_grandchild_lifecycle_vs_parent_kill(self):
        if os.name != "nt":
            self.skipTest("Windows AppContainer check parity test")
        lc = self._run_check_grandchild_scenario("lifecycle", "workspace-write")
        pk = self._run_check_grandchild_scenario("parent_kill", "workspace-write")

        for label, res in (("lifecycle", lc), ("parent_kill", pk)):
            with self.subTest(mode=label):
                self.assertEqual(res["rc"], 0, res)
                self.assertFalse(res["readyExists"], res)
                self.assertFalse(res["controllerAlive"], res)
                self.assertFalse(res["childAlive"], res)
                self.assertFalse(res["grandchildAlive"], res)
                self.assertTrue(res["unrelatedAlive"], res)
                self.assertEqual(res["recordState"], "interrupted", res)
                self.assertIsInstance(res["exitCode"], int, res)

    def test_timing_c_all_owned_hooks_procs_grandchild_and_recoverable_state_parity(self):
        """Compare lifecycle vs parent-kill across all owned hooks, PROCS+grandchild, and recovery files."""
        results = {}
        for mode in ("lifecycle", "parent_kill"):
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                data_dir = base / "data"
                ready_file = base / "ready.json"
                probe_out = base / "probe_out.json"
                child_script = base / "conv_child.py"
                child_script.write_text(
                    """import json, os, subprocess, sys, time
from pathlib import Path
marker = Path(sys.argv[1])
gc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
marker.write_text(json.dumps({"childPid": os.getpid(), "gcPid": gc.pid}), encoding="utf-8")
time.sleep(120)
""",
                    encoding="utf-8",
                )

                unrelated, unrelated_ident = _spawn_sleeper()
                host, _ = _spawn_sleeper()
                self.addCleanup(_stop_proc, unrelated)
                self.addCleanup(_stop_proc, host)

                harness = base / "run_owned_parity.py"
                harness.write_text(
                    """import json, os, subprocess, sys, threading, time, traceback
from pathlib import Path
from types import SimpleNamespace

repo = Path(sys.argv[1])
data_dir = Path(sys.argv[2])
ready_file = Path(sys.argv[3])
probe_out = Path(sys.argv[4])
host_pid = int(sys.argv[5])
child_script = Path(sys.argv[6])

sys.path.insert(0, str(repo))
from bin import server as sv
from loop import check_sessions, project_processes, repository_import, delegations, subtasks, workbench, conversation_recovery, runtime as RT

state = {}

def arm():
    try:
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not ready_file.is_file():
            time.sleep(0.05)

        # Spawn real PROCS conversation child + grandchild using sv._track_owned_proc (Job Object attached in headless)
        conv_id = "app-20261227-recov1"
        conv_dir = sv.RUNS / conv_id
        conv_dir.mkdir(parents=True, exist_ok=True)
        (conv_dir / "session.json").write_text(json.dumps({"run_id": "r" * 32, "status": "running", "msgs": [{"role": "user", "content": "recoverable"}]}), encoding="utf-8")
        (conv_dir / "events.jsonl").write_text(json.dumps({"seq": 1, "act": "say", "text": "progress-saved"}) + "\\n", encoding="utf-8")
        gc_marker = conv_dir / "gc.json"
        p_conv = subprocess.Popen([sys.executable, str(child_script), str(gc_marker)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sv.PROCS[conv_id] = p_conv
        sv._track_owned_proc(conv_id, p_conv)
        run_rec = RT.register(conv_dir, p_conv.pid, policy="workspace")
        ticket = conversation_recovery.track_run(conv_dir, run_rec["run_id"])
        for _ in range(100):
            if gc_marker.is_file():
                break
            time.sleep(0.05)
        conv_gc_pid = json.loads(gc_marker.read_text(encoding="utf-8")).get("gcPid") if gc_marker.is_file() else None

        # Register owned check_sessions job, project_processes job, repo import, debugger, and spies.
        chk_cancel, chk_done = threading.Event(), threading.Event()
        with check_sessions._lock:
            check_sessions._jobs[(str(workbench.home().resolve()), "1"*32)] = SimpleNamespace(operation_id="1"*32, cancel=chk_cancel, done=chk_done)
        pp_cancel, pp_done = threading.Event(), threading.Event()
        with project_processes._lock:
            project_processes._jobs[(str(workbench.home()), "2"*32)] = SimpleNamespace(id="2"*32, cancel=pp_cancel, done=pp_done)
        imp_stop = threading.Event()
        with repository_import._LOCK:
            repository_import._IMPORTS["imp-1"] = imp_stop

        dbg_closed = threading.Event()
        class FakeDbg:
            id = "3"*32
            closed = False
            def close(self):
                self.closed = True
                dbg_closed.set()
        workbench._debuggers["3"*32] = FakeDbg()

        # Direct Popen process in workbench._processes (mirrors non-Job / POSIX owned process).
        p_direct = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        direct_id = "4"*32
        (workbench.home() / "processes").mkdir(parents=True, exist_ok=True)
        workbench.atomic_json(
            workbench.record_path(direct_id),
            dict(id=direct_id, workspaceId="w", argv=["py"], kind="check", ownedFamily=False,
                 pid=p_direct.pid, identity=RT.identity(p_direct.pid),
                 ownerPid=os.getpid(), ownerIdentity=RT.identity(os.getpid()), state="running"),
        )
        workbench._processes[direct_id] = p_direct

        orig_before = conversation_recovery.before_shutdown
        orig_deleg = delegations.stop_all
        orig_sub = subtasks.stop_owned
        called = {"before_shutdown": 0, "delegations_stop_all": 0, "subtasks_stop_owned": 0}
        def spy_before(s):
            called["before_shutdown"] += 1
            return orig_before(s)
        def spy_deleg():
            called["delegations_stop_all"] += 1
            return orig_deleg()
        def spy_sub(s):
            called["subtasks_stop_owned"] += 1
            return orig_sub(s)
        conversation_recovery.before_shutdown = spy_before
        delegations.stop_all = spy_deleg
        subtasks.stop_owned = spy_sub

        def settle_dummies():
            while not (chk_done.is_set() and pp_done.is_set() and direct_id not in workbench._processes):
                if chk_cancel.is_set() and not chk_done.is_set():
                    chk_done.set()
                    with check_sessions._lock:
                        check_sessions._jobs.pop((str(workbench.home().resolve()), "1"*32), None)
                if pp_cancel.is_set() and not pp_done.is_set():
                    pp_done.set()
                    with project_processes._lock:
                        project_processes._jobs.pop((str(workbench.home()), "2"*32), None)
                if p_direct.poll() is not None:
                    workbench._processes.pop(direct_id, None)
                time.sleep(0.02)
        threading.Thread(target=settle_dummies, daemon=True).start()

        state.update(
            convPid=p_conv.pid, convIdent=RT.identity(p_conv.pid),
            convGcPid=conv_gc_pid, convGcIdent=RT.identity(conv_gc_pid) if conv_gc_pid else None,
            directPid=p_direct.pid, directIdent=RT.identity(p_direct.pid),
            ticketPath=str(ticket), convDir=str(conv_dir),
            chk_cancel=chk_cancel, pp_cancel=pp_cancel, imp_stop=imp_stop,
            dbg_closed=dbg_closed, called=called,
        )
        probe_out.with_suffix(".armed").write_text("1", encoding="utf-8")
    except Exception:
        probe_out.with_suffix(".err").write_text(traceback.format_exc(), encoding="utf-8")

threading.Thread(target=arm, daemon=True).start()
rc = sv.main(["--headless", "--data-dir", str(data_dir), "--port", "0", "--ready-file", str(ready_file), "--parent-pid", str(host_pid)])
out = {
    "rc": rc,
    "called": state.get("called"),
    "chkCancelled": state["chk_cancel"].is_set() if "chk_cancel" in state else False,
    "ppCancelled": state["pp_cancel"].is_set() if "pp_cancel" in state else False,
    "impStopped": state["imp_stop"].is_set() if "imp_stop" in state else False,
    "dbgClosed": state["dbg_closed"].is_set() if "dbg_closed" in state else False,
    "convPid": state.get("convPid"), "convIdent": state.get("convIdent"),
    "convGcPid": state.get("convGcPid"), "convGcIdent": state.get("convGcIdent"),
    "directPid": state.get("directPid"), "directIdent": state.get("directIdent"),
    "ticketExists": Path(state["ticketPath"]).is_file() if state.get("ticketPath") else False,
    "controlWritten": (Path(state["convDir"]) / "control.json").exists() if state.get("convDir") else None,
    "sessionReadable": json.loads((Path(state["convDir"]) / "session.json").read_text(encoding="utf-8")).get("status") if state.get("convDir") else None,
    "eventsReadable": "progress-saved" in (Path(state["convDir"]) / "events.jsonl").read_text(encoding="utf-8") if state.get("convDir") else False,
}
probe_out.write_text(json.dumps(out), encoding="utf-8")
sys.exit(rc)
""",
                    encoding="utf-8",
                )
                proc = subprocess.Popen(
                    [sys.executable, str(harness), str(ROOT), str(data_dir), str(ready_file), str(probe_out), str(host.pid), str(child_script)],
                    cwd=str(ROOT),
                    env=_clean_subprocess_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
                self.addCleanup(_stop_proc, proc)
                ready = _wait_ready(ready_file, proc)
                token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()

                armed = probe_out.with_suffix(".armed")
                errf = probe_out.with_suffix(".err")
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline and not armed.is_file() and not errf.is_file():
                    time.sleep(0.05)
                if errf.is_file():
                    self.fail(errf.read_text(encoding="utf-8"))
                self.assertTrue(armed.is_file())

                if mode == "lifecycle":
                    c, r = _http_json(
                        "POST",
                        f"{ready['baseUrl']}/api/v2/lifecycle",
                        token=token,
                        body={"confirm": True, "shutdownServer": True},
                        timeout=20.0,
                    )
                    self.assertEqual(c, 200, r)
                    self.assertIs(r.get("ok"), True, r)
                else:
                    host.terminate()
                    host.wait(timeout=5)

                rc = proc.wait(timeout=20)
                time.sleep(0.2)
                res = json.loads(probe_out.read_text(encoding="utf-8"))
                for pk, ik in (("convPid", "convIdent"), ("convGcPid", "convGcIdent"), ("directPid", "directIdent")):
                    self.addCleanup(_terminate_verified_pid, res.get(pk), res.get(ik))

                res["convAlive"] = RT.identity(res["convPid"]) == res["convIdent"]
                res["convGcAlive"] = RT.identity(res["convGcPid"]) == res["convGcIdent"] if res.get("convGcPid") else False
                res["directAlive"] = RT.identity(res["directPid"]) == res["directIdent"]
                res["unrelatedAlive"] = RT.identity(unrelated.pid) == unrelated_ident
                res["readyExists"] = ready_file.exists()
                res["procRc"] = rc
                results[mode] = res

        for mode, res in results.items():
            with self.subTest(mode=mode):
                self.assertEqual(res["procRc"], 0, res)
                self.assertFalse(res["readyExists"], res)
                # Zero double-settlement: each stop hook invoked exactly once!
                self.assertEqual(res["called"], {"before_shutdown": 1, "delegations_stop_all": 1, "subtasks_stop_owned": 1}, res)
                self.assertTrue(res["chkCancelled"], res)
                self.assertTrue(res["ppCancelled"], res)
                self.assertTrue(res["impStopped"], res)
                self.assertTrue(res["dbgClosed"], res)
                self.assertFalse(res["directAlive"], res)
                self.assertFalse(res["convAlive"], res)
                if os.name == "nt":
                    self.assertFalse(res["convGcAlive"], res)
                self.assertTrue(res["unrelatedAlive"], res)
                # Ordinary conversation stays recoverable & readable (ticket kept, no control.json written).
                self.assertTrue(res["ticketExists"], res)
                self.assertFalse(res["controlWritten"], res)
                self.assertEqual(res["sessionReadable"], "running", res)
                self.assertTrue(res["eventsReadable"], res)

    def test_simulated_pid_reuse_never_kills_wrong_process_and_triggers_parent_exit(self):
        # 1. Parent monitor detects simulated PID reuse via identity mismatch without signalling that PID.
        unrelated, unrelated_ident = _spawn_sleeper()
        self.addCleanup(_stop_proc, unrelated)
        self.assertIsNotNone(unrelated_ident)

        current_identity = ["parent-orig-001"]
        mon = sv._ParentProcessMonitor(unrelated.pid, identity_fn=lambda _pid: current_identity[0])
        self.addCleanup(mon.close)
        self.assertTrue(mon.bind())
        self.assertTrue(mon.is_alive())

        triggered = threading.Event()
        stop_ev = threading.Event()
        t = sv._start_parent_watchdog(
            unrelated.pid,
            triggered.set,
            stop_event=stop_ev,
            poll_interval=0.05,
            monitor=mon,
        )
        self.addCleanup(stop_ev.set)
        time.sleep(0.12)
        self.assertFalse(triggered.is_set())

        # Simulate OS PID reuse: PID still alive, but creation identity changed!
        current_identity[0] = "unrelated-reused-002"
        self.assertTrue(triggered.wait(timeout=3.0), "Watchdog did not trigger on simulated parent PID reuse")
        t.join(timeout=2.0)
        # Unrelated process holding that PID must NEVER be touched or killed!
        self.assertIsNone(unrelated.poll())
        self.assertEqual(RT.identity(unrelated.pid), unrelated_ident)

        # 2. Owned PROCS cleanup verifies creation identity before killing; identity mismatch or RecoveredProcess never killed!
        unrelated2, unrelated2_ident = _spawn_sleeper()
        self.addCleanup(_stop_proc, unrelated2)
        rec_proc = RT.RecoveredProcess(ROOT)
        rec_proc.pid = unrelated.pid

        orig_procs = dict(sv.PROCS)
        orig_own = dict(sv._PROC_OWNERSHIP)
        try:
            sv.PROCS.clear()
            sv._PROC_OWNERSHIP.clear()
            sv.PROCS["mismatched-sid"] = unrelated2
            sv._PROC_OWNERSHIP["mismatched-sid"] = (unrelated2, "different-creation-time-000", None)
            sv.PROCS["recovered-sid"] = rec_proc  # type: ignore[assignment]
            sv._stop_owned_procs(grace_seconds=0.0)
        finally:
            sv.PROCS.clear()
            sv.PROCS.update(orig_procs)
            with sv._PROC_OWNERSHIP_LOCK:
                sv._PROC_OWNERSHIP.clear()
                sv._PROC_OWNERSHIP.update(orig_own)

        self.assertIsNone(unrelated2.poll(), "Identity-mismatched process was wrongly terminated!")
        self.assertEqual(RT.identity(unrelated2.pid), unrelated2_ident)
        self.assertIsNone(unrelated.poll(), "RecoveredProcess bare PID was wrongly terminated!")

    def test_repeated_concurrent_shutdown_is_idempotent_and_deadlock_free(self):
        from loop.workbench_parts import workspace_routes as wsr
        from loop import workbench as W

        calls = []
        fake_sched = types.SimpleNamespace(stop=lambda: calls.append("sched"))
        fake_sv = types.SimpleNamespace(
            APP=ROOT,
            RUNS=None,
            SCHEDULED_TASKS=fake_sched,
            _mark_shutting_down=lambda: True,
        )
        errors: list[Exception] = []

        def run_once():
            try:
                wsr.stop_owned_resources(fake_sv)
                wsr.drain_owned_resources(fake_sv, timeout=0.5)
            except Exception as exc:
                errors.append(exc)

        with patch.object(W, "_processes", {}), patch.object(W, "_debuggers", {}):
            threads = [threading.Thread(target=run_once) for _ in range(4)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=5.0)
                self.assertFalse(th.is_alive(), "Concurrent shutdown deadlocked")
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), 4)

    def test_concurrent_shutdown_lock_order_no_abba_deadlock(self):
        """Deterministic 2-thread barrier regression: Thread A holds workbench._lock -> stop_owned_resources
        concurrently with Thread B calling stop_owned_resources whose stop_process enters workbench._lock.
        """
        from loop.workbench_parts import workspace_routes as wsr
        from loop import workbench as W

        a_holds_wb = threading.Event()
        b_entered = threading.Event()
        release_a = threading.Event()
        stop_calls: list[str] = []
        errors: list[Exception] = []

        def fake_stop_process(ident: str):
            with W._lock:
                stop_calls.append(ident)
            return {"ok": True, "state": "stopping"}

        fake_sv = types.SimpleNamespace(APP=ROOT, RUNS=None, SCHEDULED_TASKS=None)

        def thread_a():
            try:
                with W._lock:
                    a_holds_wb.set()
                    # Wait briefly while Thread B attempts stop_owned_resources, then enter stop_owned_resources ourselves.
                    release_a.wait(timeout=2.0)
                    wsr.stop_owned_resources(fake_sv)
            except Exception as exc:
                errors.append(exc)

        def thread_b():
            try:
                self.assertTrue(a_holds_wb.wait(timeout=3.0))
                b_entered.set()
                wsr.stop_owned_resources(fake_sv)
            except Exception as exc:
                errors.append(exc)

        with (
            patch.object(W, "_processes", {"proc-abba-1": object()}),
            patch.object(W, "_debuggers", {}),
            patch.object(W, "stop_process", side_effect=fake_stop_process),
        ):
            ta = threading.Thread(target=thread_a, name="abba-thread-a")
            tb = threading.Thread(target=thread_b, name="abba-thread-b")
            ta.start()
            tb.start()
            self.assertTrue(b_entered.wait(timeout=3.0))
            # Give Thread B time to contend on stop_owned_resources locks while Thread A holds W._lock.
            time.sleep(0.1)
            release_a.set()
            ta.join(timeout=5.0)
            tb.join(timeout=5.0)
            self.assertFalse(ta.is_alive(), "Thread A deadlocked on ABBA lock inversion")
            self.assertFalse(tb.is_alive(), "Thread B deadlocked on ABBA lock inversion")

        self.assertEqual(errors, [])
        self.assertGreaterEqual(len(stop_calls), 2)

        # Case 2 (reverse entry order): Thread B enters stop_owned_resources first and pauses before stop_process,
        # while Thread A attempts `with W._lock: stop_owned_resources(...)`.
        b_inside_stop = threading.Event()
        release_b = threading.Event()
        errors2: list[Exception] = []
        stop_calls2: list[str] = []

        def fake_stop_process_b(ident: str):
            b_inside_stop.set()
            release_b.wait(timeout=2.0)
            with W._lock:
                stop_calls2.append(ident)
            return {"ok": True, "state": "stopping"}

        def thread_b2():
            try:
                wsr.stop_owned_resources(fake_sv)
            except Exception as exc:
                errors2.append(exc)

        def thread_a2():
            try:
                self.assertTrue(b_inside_stop.wait(timeout=3.0))
                with W._lock:
                    wsr.stop_owned_resources(fake_sv)
            except Exception as exc:
                errors2.append(exc)

        with (
            patch.object(W, "_processes", {"proc-abba-2": object()}),
            patch.object(W, "_debuggers", {}),
            patch.object(W, "stop_process", side_effect=fake_stop_process_b),
        ):
            tb2 = threading.Thread(target=thread_b2, name="abba-thread-b2")
            ta2 = threading.Thread(target=thread_a2, name="abba-thread-a2")
            tb2.start()
            ta2.start()
            self.assertTrue(b_inside_stop.wait(timeout=3.0))
            time.sleep(0.1)
            release_b.set()
            tb2.join(timeout=5.0)
            ta2.join(timeout=5.0)
            self.assertFalse(tb2.is_alive(), "Thread B2 deadlocked on ABBA lock inversion")
            self.assertFalse(ta2.is_alive(), "Thread A2 deadlocked on ABBA lock inversion")

        self.assertEqual(errors2, [])
        self.assertGreaterEqual(len(stop_calls2), 2)

    def test_standalone_without_parent_pid_survives_launcher_exit_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            ready_file = base / "standalone-ready.json"

            # Short-lived launcher spawns standalone server (NO --parent-pid) and exits immediately!
            launcher_code = f"""
import subprocess, sys
from pathlib import Path
env = {repr(_clean_subprocess_env())}
p = subprocess.Popen(
    [sys.executable, {str(ROOT / 'bin' / 'server.py')!r}, "--headless", "--data-dir", {str(data_dir)!r}, "--port", "0", "--ready-file", {str(ready_file)!r}],
    cwd={str(ROOT)!r},
    env=env,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(p.pid, flush=True)
"""
            res = subprocess.run(
                [sys.executable, "-c", launcher_code],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=15,
                check=True,
            )
            srv_pid = int(res.stdout.strip())
            srv_ident = None
            ready = None
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if ready_file.is_file():
                    try:
                        ready = json.loads(filelock.read_text(ready_file))
                        srv_ident = RT.identity(srv_pid)
                        break
                    except (OSError, ValueError):
                        pass
                time.sleep(0.05)
            self.assertIsNotNone(ready, "Standalone server did not publish ready file")
            self.addCleanup(_terminate_verified_pid, srv_pid, srv_ident)
            self.assertEqual(ready["pid"], srv_pid)

            # Launcher is already dead; wait briefly and confirm standalone server stays alive & healthy!
            time.sleep(0.8)
            self.assertEqual(RT.identity(srv_pid), srv_ident)
            code, health = _http_json("GET", f"{ready['baseUrl']}/api/health")
            self.assertEqual((code, health.get("ok")), (200, True))
            self.assertTrue(ready_file.is_file())

            # Shut down standalone server explicitly via lifecycle.
            token = Path(ready["tokenPath"]).read_text(encoding="utf-8").strip()
            code_l, reply_l = _http_json(
                "POST",
                f"{ready['baseUrl']}/api/v2/lifecycle",
                token=token,
                body={"confirm": True, "shutdownServer": True},
            )
            self.assertEqual(code_l, 200, reply_l)
            self.assertIs(reply_l.get("serverShuttingDown"), True)
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline and RT.identity(srv_pid) == srv_ident:
                time.sleep(0.05)
            self.assertNotEqual(RT.identity(srv_pid), srv_ident)
            self.assertFalse(ready_file.exists())


if __name__ == "__main__":
    unittest.main()
