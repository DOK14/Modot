#!/usr/bin/env python3
"""Structural, importability, and monkeypatch-propagation tests for M5-2 loop/rewind split."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from loop import turn_rewind as TR

MAX_ALLOWED_LINES = 1450

EXPECTED_SUBMODULES = (
    "__init__",
    "attribution",
    "cli_cleanup",
    "disk_rollback",
    "rewind_flow",
    "rollback_plan",
    "snapshots",
    "storage",
    "undo_redo",
)

KEY_REEXPORTED_SYMBOLS = (
    # Public API
    "capture_turn_checkpoint",
    "load_turn_checkpoint",
    "resolve_turn_workspaces",
    "extract_clean_turns_from_events",
    "build_clean_cli_continuation_context",
    "clear_cli_rewind_context_flag",
    "rewind_route",
    "undo_route",
    # Configuration & platform flags
    "MAX_CHECKPOINTS",
    "MAX_BACKUPS",
    "GIT_MAX_FILE_BYTES",
    "GIT_MAX_TOTAL_BYTES",
    "STREAM_CHUNK_BYTES",
    "FS_MAX_FILE_BYTES",
    "FS_MAX_TOTAL_BYTES",
    "FS_MAX_FILES",
    "STOP_WAIT_TIMEOUT_SEC",
    "STOP_POLL_INTERVAL_SEC",
    "_IS_WINDOWS",
    "_CASE_INSENSITIVE_PATHS",
    "_ATTRIBUTION_WRITE_TOOLS",
    "_ATTRIBUTION_DELETE_TOOLS",
    "_ATTRIBUTION_RENAME_TOOLS",
    "_ATTRIBUTION_SHELL_TOOLS",
    # External module bindings used/patched via facade
    "EI",
    "OPS",
    "W",
    "FileLock",
    "atomic_json",
    "read_text",
    "io_path",
    "resolve_path",
    # Private helpers imported or monkeypatched by tests
    "_atomic_write_bytes",
    "_atomic_write_from_blob",
    "_backup_disk_before_mutate",
    "_backups_dir",
    "_case_aliases",
    "_current_generation",
    "_default_posix_mode",
    "_drop_duplicate_new_case_aliases",
    "_execute_workspaces_rollback",
    "_is_link_or_junction",
    "_is_run_active",
    "_path_dedup_key",
    "_path_state_matches",
    "_safe_target_path",
    "_same_volume_case_alias",
    "_store_blob_from_file",
    "_verify_blob_readable",
    "_walk_fs_files",
    "_write_events_bytes_safe",
)


class TestM52RewindSplit(unittest.TestCase):
    def test_line_limits_for_facade_and_all_submodules(self) -> None:
        facade = REPO_ROOT / "loop" / "turn_rewind.py"
        rewind_dir = REPO_ROOT / "loop" / "rewind"
        self.assertTrue(facade.is_file(), "loop/turn_rewind.py missing")
        self.assertTrue(rewind_dir.is_dir(), "loop/rewind/ directory missing")

        actual_submodules = sorted(p.stem for p in rewind_dir.glob("*.py"))
        self.assertEqual(actual_submodules, sorted(EXPECTED_SUBMODULES))

        targets = [facade, *sorted(rewind_dir.glob("*.py"))]
        for path in targets:
            raw = path.read_bytes()
            self.assertNotIn(b"\r\n", raw, f"CRLF detected in {path.relative_to(REPO_ROOT).as_posix()}")
            line_count = len(raw.splitlines())
            self.assertLessEqual(
                line_count,
                MAX_ALLOWED_LINES,
                f"{path.relative_to(REPO_ROOT).as_posix()} has {line_count}L > {MAX_ALLOWED_LINES}L",
            )

    def test_facade_reexports_all_key_symbols(self) -> None:
        missing = [sym for sym in KEY_REEXPORTED_SYMBOLS if not hasattr(TR, sym)]
        self.assertEqual(missing, [], f"Missing re-exports on loop.turn_rewind: {missing}")

    def test_isolated_importability_facade_and_direct_submodules(self) -> None:
        env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
        env.pop("PYTHONPATH", None)

        proc_facade = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                "import sys; sys.path.insert(0, '.'); import loop.turn_rewind as TR; "
                "assert callable(TR.rewind_route) and callable(TR.undo_route)",
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc_facade.returncode, 0, proc_facade.stderr or proc_facade.stdout)

        for mod in EXPECTED_SUBMODULES:
            if mod == "__init__":
                continue
            with self.subTest(submodule=mod):
                proc_sub = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        "-c",
                        f"import sys; sys.path.insert(0, '.'); "
                        f"import loop.rewind.{mod} as sub; "
                        f"tr = sub._tr(); assert tr.__name__ == 'loop.turn_rewind'",
                    ],
                    cwd=str(REPO_ROOT),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(proc_sub.returncode, 0, proc_sub.stderr or proc_sub.stdout)

    def test_monkeypatch_propagation_through_facade(self) -> None:
        # 1. Mutable flag on facade propagates into storage._path_dedup_key & _rel_key
        with patch.object(TR, "_CASE_INSENSITIVE_PATHS", True):
            self.assertEqual(TR._path_dedup_key("AbC/DeF"), "abc/def")
            self.assertEqual(TR._rel_key("Src/App.PY"), "src/app.py")
        with patch.object(TR, "_CASE_INSENSITIVE_PATHS", False):
            self.assertEqual(TR._path_dedup_key("AbC/DeF"), "AbC/DeF")
            self.assertEqual(TR._rel_key("Src/App.PY"), "Src/App.PY")

        with tempfile.TemporaryDirectory(prefix="modot-m5-2-split-") as td:
            run_dir = Path(td)

            # 2. Patching sibling helper _atomic_write_bytes intercepts storage._store_blob
            seen_writes: list[tuple[Path, bytes]] = []
            orig_awb = TR._atomic_write_bytes

            def _spy_awb(path: Path, data: bytes, *, mode: int | None = None) -> None:
                seen_writes.append((path, data))
                return orig_awb(path, data, mode=mode)

            with patch.object(TR, "_atomic_write_bytes", side_effect=_spy_awb):
                digest, written = TR._store_blob(run_dir, b"hello-rewind-facade")
            self.assertEqual(written, len(b"hello-rewind-facade"))
            self.assertEqual(len(seen_writes), 1)
            self.assertEqual(seen_writes[0][0].name, digest)

            # 3. Patching _verify_blob_readable intercepts snapshots._validate_backup_entry
            with patch.object(TR, "_verify_blob_readable", return_value=(False, "injected_unreadable")):
                ok, reason = TR._validate_backup_entry(
                    run_dir,
                    {
                        "existedBeforeRollback": True,
                        "afterBlob": digest,
                        "afterSize": len(b"hello-rewind-facade"),
                        "rel": "a.txt",
                    },
                )
            self.assertFalse(ok)
            self.assertEqual(reason, "injected_unreadable")

            # 4. Patching atomic_json intercepts storage._append_rewind_journal
            journal_calls: list[Path] = []
            with patch.object(TR, "atomic_json", side_effect=lambda p, _d: journal_calls.append(p)):
                TR._append_rewind_journal(run_dir, {"rewindId": "abcd1234", "status": "applied"})
            self.assertEqual(len(journal_calls), 1)
            self.assertEqual(journal_calls[0].name, "rewind-history.json")

            # 5. Patching MAX_CHECKPOINTS propagates into snapshots._prune_checkpoints default arg
            cp_dir = TR._checkpoints_dir(run_dir)
            cp_dir.mkdir(parents=True, exist_ok=True)
            for idx in range(4):
                (cp_dir / f"run-{idx}.json").write_text(
                    json.dumps({"createdAt": float(100 + idx), "workspaces": []}),
                    encoding="utf-8",
                )
            with patch.object(TR, "MAX_CHECKPOINTS", 2):
                TR._prune_checkpoints(run_dir)
            remaining = sorted(p.name for p in cp_dir.glob("*.json"))
            self.assertEqual(remaining, ["run-2.json", "run-3.json"])

            # 6. Patching _execute_workspaces_rollback intercepts disk_rollback._rollback_workspaces
            exec_called: list[bool] = []
            with (
                patch.object(TR, "_plan_workspaces_rollback", return_value=([], {"restored": []}, [])),
                patch.object(
                    TR,
                    "_execute_workspaces_rollback",
                    side_effect=lambda _rd, _pl, _es: (exec_called.append(True) or ({"ok": True}, [])),
                ),
            ):
                res, changes = TR._rollback_workspaces(run_dir, None, restore_files=True)
            self.assertEqual(exec_called, [True])
            self.assertEqual(res, {"ok": True})
            self.assertEqual(changes, [])


if __name__ == "__main__":
    unittest.main()
