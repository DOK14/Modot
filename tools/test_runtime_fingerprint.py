"""Exercise runtime fingerprint reuse across concurrent checks and watch changes."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from loop import directory_generation as D, safe_executor as S
from loop.tools import set_stop
from loop.workbench import Problem


class RuntimeFingerprint(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.module = self.runtime / "module.py"
        self.module.write_bytes(b"old")

    def _concurrent_fingerprints(self):
        workers = 6
        real_generation = D.generation
        walk = os.walk
        all_observing = threading.Event()
        duplicate = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        observations = 0
        scans = 0

        def observe(path):
            nonlocal observations
            value = real_generation(path)
            with lock:
                observations += 1
                if observations == workers:
                    all_observing.set()
            return value

        def slow_walk(path):
            nonlocal scans
            with lock:
                scans += 1
                if scans > 1:
                    duplicate.set()
            if not release.wait(10):
                raise AssertionError("fixture scan was not released")
            return walk(path)

        with (patch.object(D, "generation", side_effect=observe),
              patch.object(S.os, "walk", side_effect=slow_walk),
              ThreadPoolExecutor(max_workers=workers) as executor):
            jobs = [executor.submit(S._runtime_fingerprint, self.runtime) for _ in range(workers)]
            try:
                self.assertTrue(all_observing.wait(5))
                self.assertFalse(duplicate.wait(.25), "one watch generation started multiple scans")
            finally:
                release.set()
            fingerprints = {job.result(5) for job in jobs}
        self.assertEqual(scans, 1)
        self.assertEqual(len(fingerprints), 1)
        return fingerprints.pop()

    @unittest.skipUnless(os.name == "nt", "requires Windows directory notifications")
    def test_one_scan_again_after_real_watch_eviction(self):
        initial = self._concurrent_fingerprints()
        generation = D.generation(self.runtime)
        for index in range(32):
            directory = self.root / str(index)
            directory.mkdir()
            self.assertIsNotNone(D.generation(directory))
        self.assertNotEqual(D.generation(self.runtime), generation)
        self.assertEqual(self._concurrent_fingerprints(), initial)
        self.module.write_bytes(b"new")
        self.assertNotEqual(S._runtime_fingerprint(self.runtime), initial)

    @unittest.skipUnless(os.name == "nt", "requires Windows directory notifications")
    def test_a_change_during_a_scan_is_checked_again(self):
        walked = threading.Event()
        changed = threading.Event()
        walk = os.walk

        def pause_after_read(path):
            yield from walk(path)
            if not walked.is_set():
                walked.set()
                if not changed.wait(10):
                    raise AssertionError("fixture change was not released")

        original = S._runtime_fingerprint(self.runtime)
        self.module.write_bytes(b"mid")
        before = D.generation(self.runtime)
        with (patch.object(S.os, "walk", side_effect=pause_after_read),
              ThreadPoolExecutor(max_workers=1) as executor):
            job = executor.submit(S._runtime_fingerprint, self.runtime)
            try:
                self.assertTrue(walked.wait(5))
                stamp = self.module.stat()
                self.module.write_bytes(b"new")
                os.utime(self.module, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertNotEqual(D.generation(self.runtime), before)
            finally:
                changed.set()
            current = job.result(5)
        self.assertNotEqual(current, original)
        self.assertEqual(current, S._runtime_fingerprint(self.runtime))

    def test_cancelling_the_first_caller_does_not_cancel_the_scan(self):
        started = threading.Event()
        release = threading.Event()
        stopped = threading.Event()
        walk = os.walk

        def paused_walk(path):
            started.set()
            if not release.wait(10):
                raise AssertionError("fixture scan was not released")
            return walk(path)

        def fingerprint():
            previous = set_stop(stopped.is_set)
            try:
                return S._runtime_fingerprint(self.runtime)
            finally:
                set_stop(previous)

        with (patch.object(D, "generation", return_value=1),
              patch.object(S.os, "walk", side_effect=paused_walk) as scan,
              ThreadPoolExecutor(max_workers=2) as executor):
            first = executor.submit(fingerprint)
            try:
                self.assertTrue(started.wait(5))
                second = executor.submit(S._runtime_fingerprint, self.runtime)
                stopped.set()
                with self.assertRaises(Problem) as cancelled:
                    first.result(2)
                self.assertEqual(cancelled.exception.code, "cancelled")
            finally:
                release.set()
            self.assertEqual(second.result(5), S._runtime_fingerprint(self.runtime))
            self.assertEqual(scan.call_count, 1)

    def test_failed_scan_surfaces_original_error_and_can_be_retried(self):
        with patch.object(D, "generation", return_value=1):
            with patch.object(S.os, "walk", side_effect=TimeoutError("runtime read timed out")):
                with self.assertRaisesRegex(TimeoutError, "runtime read timed out"):
                    S._runtime_fingerprint(self.runtime)
            self.assertTrue(S._runtime_fingerprint(self.runtime))

    def test_missing_watch_does_not_allow_contents_to_be_reused(self):
        with patch.object(D, "generation", return_value=None):
            first = S._runtime_fingerprint(self.runtime)
            self.module.write_bytes(b"new")
            self.assertNotEqual(S._runtime_fingerprint(self.runtime), first)


if __name__ == "__main__":
    unittest.main()
