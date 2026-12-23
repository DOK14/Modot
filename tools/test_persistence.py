"""Windows replacement while a reader owns the old file handle."""

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from loop.filelock import atomic_json


class PersistenceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_atomic_replace_waits_for_short_reader_without_losing_old_data(self):
        root = Path(__file__).resolve().parents[1] / "runs" / "_persistence-tests"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            path = Path(directory) / "record.json"
            atomic_json(path, {"revision": 1})
            errors = []

            def write():
                try:
                    atomic_json(path, {"revision": 2})
                except Exception as error:
                    errors.append(error)

            with path.open("rb") as reader:
                worker = threading.Thread(target=write)
                worker.start()
                time.sleep(0.08)
                self.assertEqual(json.loads(reader.read()), {"revision": 1})
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(json.loads(path.read_text()), {"revision": 2})

    @unittest.skipUnless(os.name == "nt", "Windows sharing semantics")
    def test_registry_read_waits_for_short_exclusive_file_handle(self):
        import ctypes
        from ctypes import wintypes as T
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch
        from loop import workbench as W

        root = Path(__file__).resolve().parents[1] / "runs" / "_persistence-tests"
        root.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=root) as directory,
            patch.object(W.P, "data_root", return_value=Path(directory)),
        ):
            project = Path(directory) / "project"
            project.mkdir()
            workspace = W.register(str(project))
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateFileW.argtypes = [
                T.LPCWSTR,
                T.DWORD,
                T.DWORD,
                T.LPVOID,
                T.DWORD,
                T.DWORD,
                T.HANDLE,
            ]
            kernel.CreateFileW.restype = T.HANDLE
            kernel.CloseHandle.argtypes = [T.HANDLE]
            handle = kernel.CreateFileW(
                str(W.home() / "registry.json"), 0x80000000, 0, None, 3, 128, None
            )
            self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
            try:
                with ThreadPoolExecutor(1) as pool:
                    future = pool.submit(
                        W.handle,
                        "GET",
                        "/api/v2/bootstrap",
                        {},
                        {},
                        type("Server", (), {"APP": project, "POLICY": "readonly"})(),
                    )
                    time.sleep(0.1)
                    waiting = not future.done()
                    kernel.CloseHandle(handle)
                    handle = None
                    code, result = future.result(timeout=5)
                self.assertTrue(
                    waiting,
                    "Registry read returned before the transient sharing lock was released",
                )
                self.assertEqual(code, 200, result)
                self.assertEqual(result["workspaces"][0]["id"], workspace["id"])
            finally:
                if handle:
                    kernel.CloseHandle(handle)


if __name__ == "__main__":
    unittest.main()
