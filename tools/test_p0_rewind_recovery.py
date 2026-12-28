"""Comprehensive reproduction and acceptance verification tests for P0-01 and P0-02 turn rewind recovery."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from loop import change_history as CH
from loop import event_index as EI
from loop import projects as PRJ
from loop import turn_rewind as TR
from loop import workbench as W
from loop.windows_paths import io_path, resolve_path
from tools.test_turn_rewind import _file_receipts


SIZE_20M_MINUS_1 = 20 * 1024 * 1024 - 1  # 20,971,519 bytes
SIZE_20M_EXACT = 20 * 1024 * 1024        # 20,971,520 bytes
SIZE_20M_PLUS_1 = 20 * 1024 * 1024 + 1   # 20,971,521 bytes


def _find_git_exe() -> str | None:
    if os.environ.get("HARNESS_GIT") and Path(os.environ["HARNESS_GIT"]).is_file():
        return os.environ["HARNESS_GIT"]
    return shutil.which("git")


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    exe = _find_git_exe()
    if not exe:
        raise unittest.SkipTest("git executable unavailable")
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test Bot",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test Bot",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.run(
        [exe, "-c", "core.autocrlf=false", "-c", "core.longpaths=true", "-C", str(cwd), *args],
        capture_output=True,
        check=True,
        env=env,
    )


def _init_git_repo(cwd: Path) -> None:
    _run_git(cwd, "init")
    _run_git(cwd, "config", "core.autocrlf", "false")


def _write_events(events_path: Path, rows: list[dict]) -> None:
    lines = []
    for seq, row in enumerate(rows, 1):
        rec = {"seq": seq, "t": "12:00:00", "at": 1700000000.0 + seq}
        rec.update(row)
        lines.append(json.dumps(rec, ensure_ascii=False))
    events_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8", newline="\n")


def _write_deterministic_large_file(path: Path, size: int, seed_byte: int = 0x5A) -> str:
    """Stream-write a deterministic non-uniform payload of exact `size` bytes and return its SHA-256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    chunk_unit = bytes(((seed_byte + i) % 251) for i in range(65536))
    remaining = size
    with path.open("wb") as fh:
        block_idx = 0
        while remaining > 0:
            take = min(remaining, len(chunk_unit))
            buf = bytearray(chunk_unit[:take])
            if take >= 4:
                buf[0] = (block_idx >> 24) & 0xFF
                buf[1] = (block_idx >> 16) & 0xFF
                buf[2] = (block_idx >> 8) & 0xFF
                buf[3] = block_idx & 0xFF
            fh.write(buf)
            hasher.update(buf)
            remaining -= take
            block_idx += 1
    return hasher.hexdigest()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with io_path(path).open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


class RewindRecoveryTestBase(unittest.TestCase):
    def setUp(self):
        temporary = io_path(tempfile.gettempdir(), tree=True)
        self.temp = tempfile.TemporaryDirectory(prefix="modot-p0-rewind-", dir=temporary)
        self.addCleanup(self.temp.cleanup)
        self.root = resolve_path(self.temp.name, strict=True)

        p = patch.object(W.P, "data_root", return_value=self.root)
        p.start()
        self.addCleanup(p.stop)

        git_bin = _find_git_exe()
        env_patch = {
            "HARNESS_HOOKS": str(self.root / "no-user-hooks.json"),
            "HARNESS_HABITS": str(self.root / "owned-habits.md"),
            "HARNESS_HABITS_INDEX": str(self.root / "owned-habits.json"),
            "HARNESS_BASELINE_HITS": str(self.root / "baseline-hits.jsonl"),
        }
        if git_bin:
            env_patch["HARNESS_GIT"] = git_bin
        ep = patch.dict("os.environ", env_patch)
        ep.start()
        self.addCleanup(ep.stop)

        root = self.root
        self.active_procs: dict[str, object] = {}

        class FakeServer:
            APP = root
            POLICY = "trusted"

            def __init__(self, procs_map):
                self._procs = procs_map

            def _start(self, text, cwd, blank, *, reserved_sid=None):
                ident = reserved_sid or "session-" + str(len(list((root / "runs").glob("session-*"))))
                d = root / "runs" / ident
                d.mkdir(parents=True, exist_ok=True)
                (d / "cwd.txt").write_text(cwd, encoding="utf-8")
                return 200, {"session": ident}

            def _resolve_sid(self, ident):
                p_runs = root / "runs" / ident
                if p_runs.is_dir():
                    return p_runs
                p_direct = root / ident
                return p_direct if p_direct.is_dir() else None

            def _active_proc(self, d):
                proc = self._procs.get(d.name)
                if proc is not None and proc.poll() is None:
                    return proc
                return None

            def _continue(self, directory, text, **kwargs):
                return 200, {"text": text, "policy": kwargs.get("policy")}

        self.sv = FakeServer(self.active_procs)

        def _join_record_worker():
            from loop import conversation_record as CR

            with CR._queue:
                worker = CR._worker
            if worker is not None:
                worker.join(timeout=5)

        self.addCleanup(_join_record_worker)

    def call(self, method: str, suffix: str = "", body: dict | None = None):
        return W.handle(method, "/api/v2/conversations/threads" + suffix, {}, body or {}, self.sv)

    def _create_thread(self, title: str = "测试对话") -> tuple[str, Path]:
        code, item = self.call("POST", body={"title": title})
        self.assertEqual(code, 200, item)
        cid = item["id"]
        run_dir = self.sv._resolve_sid(cid)
        assert run_dir is not None
        return cid, run_dir

    def _bind_folder(self, cid: str, folder: Path, res_id: str = "res-code") -> tuple[dict, dict]:
        ws = W.register(str(folder))
        res = {
            "id": res_id,
            "name": folder.name,
            "path": str(resolve_path(folder)),
            "kind": "code",
            "permission": "read",
            "write": True,
        }

        def _patch(data):
            th = data["threads"][cid]
            th["workResource"] = dict(res)
            th["workspaceId"] = ws["id"]
            th["resourceIds"] = [res_id]

        W.change_registry(_patch)
        return res, ws

    def _record_verified_write(
        self,
        cid: str,
        res: dict,
        ws: dict,
        run_id: str,
        op_id: str,
        rel_path: str,
        old_bytes: bytes | None,
        new_bytes: bytes | None,
    ) -> None:
        """Perform a disk write/create/delete and record a verified change_history entry."""
        target = Path(ws["path"]) / rel_path
        if new_bytes is not None:
            CH.prepare(
                cid,
                res,
                ws,
                {
                    "id": op_id,
                    "operation": "write",
                    "source": {"runId": run_id, "actor": "agent", "tool": "write_project_file"},
                    "target": {"relative_path": rel_path},
                    "fileOnly": True,
                },
                file_effect=(old_bytes, new_bytes),
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(new_bytes)
            CH.finish(
                cid,
                op_id,
                ws,
                verified=[
                    {
                        "path": rel_path,
                        "before": None if old_bytes is None else W.digest(old_bytes),
                        "after": W.digest(new_bytes),
                    }
                ],
            )
        else:
            CH.prepare(
                cid,
                res,
                ws,
                {
                    "id": op_id,
                    "operation": "write",
                    "source": {"runId": run_id, "actor": "agent", "tool": "delete_project_file"},
                    "target": {"relative_path": rel_path},
                    "fileOnly": True,
                },
            )
            target.unlink()
            CH.finish(
                cid,
                op_id,
                ws,
                verified=[
                    {
                        "path": rel_path,
                        "before": None if old_bytes is None else W.digest(old_bytes),
                        "after": None,
                    }
                ],
            )


class P0RewindRecoveryTests(RewindRecoveryTestBase):
    # ==================================================================
    # P0-01: Large file streaming backup, thresholds, failures, crash recovery
    # ==================================================================

    def test_p0_01_repro_large_file_git_and_plain_dir(self):
        """P0-01 baseline repro: 20 MiB + 1 byte file created after checkpoint must round-trip cleanly."""
        for kind in ("git", "plain"):
            with self.subTest(workspace_kind=kind):
                cid, run_dir = self._create_thread(f"P0-01-{kind}")
                folder = self.root / f"ws-{kind}"
                folder.mkdir()
                (folder / "control.txt").write_text("control-v0\n", encoding="utf-8")
                if kind == "git":
                    _init_git_repo(folder)
                    _run_git(folder, "add", "control.txt")
                    _run_git(folder, "commit", "-m", "init control")

                run_id = f"run-large-{kind}"
                TR.capture_turn_checkpoint(run_dir, run_id, [folder], conversation_id=cid)

                large_path = folder / "large.bin"
                expected_sha = _write_deterministic_large_file(large_path, SIZE_20M_PLUS_1, seed_byte=0x33)
                expected_mode = int(large_path.stat().st_mode) & 0o777
                self.assertEqual(large_path.stat().st_size, SIZE_20M_PLUS_1)

                _write_events(
                    run_dir / "events.jsonl",
                    [
                        {"run_id": "run-prev", "act": "user", "text": "上一轮"},
                        {"run_id": "run-prev", "act": "say", "role": "executor", "turn": 1, "text": "上一轮回复"},
                        {"run_id": "run-prev", "act": "end", "status": "success", "turns": 1},
                        {"run_id": run_id, "act": "run_config", "crew": "l0"},
                        {"run_id": run_id, "act": "user", "text": "生成大文件"},
                        {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": expected_sha, "args": {"relative_path": "large.bin"}},
                        {"run_id": run_id, "act": "end", "status": "success", "turns": 1},
                    ],
                )

                rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
                self.assertEqual(rw_code, 200, rw_res)
                fb = rw_res["fileRollback"]
                rewind_id = rw_res["rewindId"]

                self.assertEqual(fb["status"], "rolled_back", rw_res)
                self.assertFalse(large_path.exists())
                self.assertEqual(fb["warnings"], [])

                undo_code, undo_res = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
                self.assertEqual(undo_code, 200, undo_res)
                self.assertEqual(undo_res["warnings"], [])
                self.assertTrue(large_path.exists())
                self.assertEqual(large_path.stat().st_size, SIZE_20M_PLUS_1)
                self.assertEqual(_sha256_file(large_path), expected_sha)
                if os.name != "nt":
                    self.assertEqual(int(large_path.stat().st_mode) & 0o777, expected_mode)
                self.assertEqual((folder / "control.txt").read_text(encoding="utf-8"), "control-v0\n")

    def test_p0_01_thresholds_added_expansion_and_file_dir_swap_git_and_plain(self):
        """P0-01: Git & plain dir across 20,971,519 / 20,971,520 / 20,971,521 B for add, expand, and file<->dir swap."""
        for kind in ("git", "plain"):
            for idx, size in enumerate((SIZE_20M_MINUS_1, SIZE_20M_EXACT, SIZE_20M_PLUS_1)):
                with self.subTest(workspace_kind=kind, size=size):
                    cid, run_dir = self._create_thread(f"P0-01-thresh-{kind}-{size}")
                    folder = self.root / f"thresh-{kind}-{idx}"
                    folder.mkdir()
                    (folder / "expand.bin").write_bytes(b"small-v0\n")
                    (folder / "clash").write_bytes(b"orig-clash-file\n")
                    (folder / "dir2file").mkdir()
                    (folder / "dir2file" / "inner.txt").write_bytes(b"orig-inner\n")
                    if kind == "git":
                        _init_git_repo(folder)
                        _run_git(folder, "add", ".")
                        _run_git(folder, "commit", "-m", "initial")

                    run_id = f"run-thresh-{kind}-{idx}"
                    TR.capture_turn_checkpoint(run_dir, run_id, [folder], conversation_id=cid)

                    # 1. Added large file
                    sha_added = _write_deterministic_large_file(folder / "added.bin", size, seed_byte=0x11 + idx)
                    # 2. In-turn expansion of existing small file
                    sha_expand = _write_deterministic_large_file(folder / "expand.bin", size, seed_byte=0x41 + idx)
                    # 3. File -> Dir swap containing a large file
                    (folder / "clash").unlink()
                    (folder / "clash").mkdir()
                    sha_clash_child = _write_deterministic_large_file(folder / "clash" / "big.bin", size, seed_byte=0x71 + idx)
                    # 4. Dir -> File swap replaced by a large file
                    shutil.rmtree(folder / "dir2file")
                    sha_dir2file = _write_deterministic_large_file(folder / "dir2file", size, seed_byte=0x91 + idx)

                    _write_events(
                        run_dir / "events.jsonl",
                        [
                            {"run_id": run_id, "act": "run_config", "crew": "l0"},
                            {"run_id": run_id, "act": "user", "text": "大文件全形态操作"},
                            {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": sha_added, "args": {"relative_path": "added.bin"}},
                            {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": sha_expand, "args": {"relative_path": "expand.bin"}},
                            {"run_id": run_id, "act": "tool", "tool": "delete_project_file", "state": "completed", "ok": True, "args": {"relative_path": "clash"}},
                            {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": sha_clash_child, "args": {"relative_path": "clash/big.bin"}},
                            {"run_id": run_id, "act": "tool", "tool": "delete_project_file", "state": "completed", "ok": True, "args": {"relative_path": "dir2file/inner.txt"}},
                            {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": sha_dir2file, "args": {"relative_path": "dir2file"}},
                            {"run_id": run_id, "act": "end", "status": "success"},
                        ],
                    )

                    # Rewind -> verify exact pre-turn files & types
                    rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
                    self.assertEqual(rw_code, 200, rw_res)
                    self.assertEqual(rw_res["fileRollback"]["status"], "rolled_back", rw_res["fileRollback"])
                    self.assertEqual(rw_res["fileRollback"]["warnings"], [])
                    self.assertFalse((folder / "added.bin").exists())
                    self.assertEqual((folder / "expand.bin").read_bytes(), b"small-v0\n")
                    self.assertTrue((folder / "clash").is_file())
                    self.assertEqual((folder / "clash").read_bytes(), b"orig-clash-file\n")
                    self.assertTrue((folder / "dir2file").is_dir())
                    self.assertEqual((folder / "dir2file" / "inner.txt").read_bytes(), b"orig-inner\n")

                    # Undo -> verify byte-for-byte SHA-256 and exact path types
                    u_code, u_res = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rw_res["rewindId"]})
                    self.assertEqual(u_code, 200, u_res)
                    self.assertEqual(u_res["warnings"], [])
                    self.assertTrue((folder / "added.bin").is_file())
                    self.assertEqual((folder / "added.bin").stat().st_size, size)
                    self.assertEqual(_sha256_file(folder / "added.bin"), sha_added)
                    self.assertEqual((folder / "expand.bin").stat().st_size, size)
                    self.assertEqual(_sha256_file(folder / "expand.bin"), sha_expand)
                    self.assertTrue((folder / "clash").is_dir())
                    self.assertEqual((folder / "clash" / "big.bin").stat().st_size, size)
                    self.assertEqual(_sha256_file(folder / "clash" / "big.bin"), sha_clash_child)
                    self.assertTrue((folder / "dir2file").is_file())
                    self.assertEqual((folder / "dir2file").stat().st_size, size)
                    self.assertEqual(_sha256_file(folder / "dir2file"), sha_dir2file)

        # Verify POSIX mode bits are preserved when streaming restore via _atomic_write_from_blob
        with self.subTest(case="posix_mode_streaming_restore"):
            cid_m, run_dir_m = self._create_thread("P0-01-POSIX-Mode")
            folder_m = self.root / "posix-mode-dir"
            folder_m.mkdir()
            src_file = folder_m / "script.bin"
            src_file.write_bytes(b"#!/bin/sh\necho stream\n")
            blob_id, sz, _ = TR._store_blob_from_file(run_dir_m, src_file)
            dest_file = folder_m / "restored_script.bin"
            chmod_calls: list[int] = []
            with patch.object(TR, "_IS_WINDOWS", False), patch.object(
                os, "chmod", side_effect=lambda _p, m: chmod_calls.append(m)
            ):
                TR._atomic_write_from_blob(run_dir_m, blob_id, dest_file, mode=0o755, expected_size=sz)
            self.assertEqual(chmod_calls, [0o755])
            self.assertEqual(dest_file.read_bytes(), b"#!/bin/sh\necho stream\n")

    def test_p0_01_backup_failure_enospc_unreadable_and_dependency_pruning(self):
        """P0-01: Injected ENOSPC / unreadable backup preserves files & dependent ops; undo doesn't delete skipped file."""
        # Subtest A: Mixed small + large file with ENOSPC on large file (Git & plain)
        for kind in ("git", "plain"):
            with self.subTest(case=f"enospc_mixed_{kind}"):
                cid, run_dir = self._create_thread(f"P0-01-ENOSPC-{kind}")
                folder = self.root / f"enospc-{kind}"
                folder.mkdir()
                (folder / "small.txt").write_bytes(b"small-v0\n")
                if kind == "git":
                    _init_git_repo(folder)
                    _run_git(folder, "add", ".")
                    _run_git(folder, "commit", "-m", "init")

                run_id = f"run-enospc-{kind}"
                TR.capture_turn_checkpoint(run_dir, run_id, [folder], conversation_id=cid)
                (folder / "small.txt").write_bytes(b"small-v1\n")
                sha_large = _write_deterministic_large_file(folder / "large.bin", SIZE_20M_PLUS_1, seed_byte=0x22)

                _write_events(
                    run_dir / "events.jsonl",
                    [
                        {"run_id": run_id, "act": "user", "text": "写大小文件"},
                        {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": _sha256_file(folder / "small.txt"), "args": {"relative_path": "small.txt"}},
                        {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": sha_large, "args": {"relative_path": "large.bin"}},
                        {"run_id": run_id, "act": "end", "status": "success"},
                    ],
                )

                orig_store = TR._store_blob_from_file

                def _fail_enospc_on_large(rdir, src):
                    if Path(src).name == "large.bin":
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return orig_store(rdir, src)

                with patch.object(TR, "_store_blob_from_file", side_effect=_fail_enospc_on_large):
                    rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})

                self.assertEqual(rw_code, 200, rw_res)
                fb = rw_res["fileRollback"]
                self.assertEqual(fb["status"], "partial", fb)
                self.assertEqual(fb["restored"], ["small.txt"])
                self.assertEqual(fb["removed"], [])
                self.assertIn("large.bin", fb["skipped"])
                self.assertTrue(any("large.bin" in w for w in fb["warnings"]))
                # small.txt rolled back, large.bin preserved intact on disk!
                self.assertEqual((folder / "small.txt").read_bytes(), b"small-v0\n")
                self.assertTrue((folder / "large.bin").exists())
                self.assertEqual(_sha256_file(folder / "large.bin"), sha_large)

                # Manifest distinguishes applied vs skipped; undo ONLY touches small.txt, NEVER deletes large.bin!
                mf = json.loads((run_dir / "rewind-backups" / rw_res["rewindId"] / "manifest.json").read_text(encoding="utf-8"))
                applied_rels = [e["rel"] for ws in mf["appliedFileChanges"] for e in ws["entries"]]
                self.assertEqual(applied_rels, ["small.txt"])
                self.assertIn("large.bin", mf["skippedFileChanges"])

                u_code, u_res = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rw_res["rewindId"]})
                self.assertEqual(u_code, 200, u_res)
                self.assertEqual(u_res["restoredFiles"], ["small.txt"])
                self.assertEqual((folder / "small.txt").read_bytes(), b"small-v1\n")
                self.assertTrue((folder / "large.bin").exists())
                self.assertEqual(_sha256_file(folder / "large.bin"), sha_large)

        # Subtest B: Unreadable backup during undo does NOT consume rewind record; retry works after repair
        with self.subTest(case="unreadable_backup_on_undo_preserves_retry"):
            cid, run_dir = self._create_thread("P0-01-UnreadableUndo")
            folder = self.root / "unreadable-undo"
            folder.mkdir()
            (folder / "doc.txt").write_bytes(b"v0\n")
            TR.capture_turn_checkpoint(run_dir, "run-u1", [folder], conversation_id=cid)
            (folder / "doc.txt").write_bytes(b"v1-important\n")
            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "run-u1", "act": "user", "text": "改文档"},
                    {"run_id": "run-u1", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": _sha256_file(folder / "doc.txt"), "args": {"relative_path": "doc.txt"}},
                    {"run_id": "run-u1", "act": "end", "status": "success"},
                ],
            )
            rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(rw_code, 200, rw_res)
            rewind_id = rw_res["rewindId"]
            ev_post_rewind = (run_dir / "events.jsonl").read_text(encoding="utf-8")

            # Temporarily make backup blob unreadable
            with patch.object(TR, "_verify_blob_readable", return_value=(False, "blob_unreadable:PermissionError")):
                uc_fail, ur_fail = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
            self.assertEqual(uc_fail, 409, ur_fail)
            self.assertEqual(ur_fail["code"], "rewind_undo_backup_missing")
            self.assertEqual((folder / "doc.txt").read_bytes(), b"v0\n")
            self.assertEqual((run_dir / "events.jsonl").read_text(encoding="utf-8"), ev_post_rewind)
            mf = json.loads((run_dir / "rewind-backups" / rewind_id / "manifest.json").read_text(encoding="utf-8"))
            self.assertFalse(mf.get("undone"))

            # After backup becomes readable again, retry succeeds!
            uc_ok, ur_ok = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
            self.assertEqual(uc_ok, 200, ur_ok)
            self.assertEqual((folder / "doc.txt").read_bytes(), b"v1-important\n")

        # Subtest C: File <-> Dir swap dependency pruning when child/placeholder backup fails
        with self.subTest(case="swap_dependency_pruning_on_backup_fail"):
            cid, run_dir = self._create_thread("P0-01-SwapPrune")
            folder = self.root / "swap-prune"
            folder.mkdir()
            (folder / "clash").write_bytes(b"orig-clash\n")
            (folder / "dir2file").mkdir()
            (folder / "dir2file" / "inner.txt").write_bytes(b"orig-inner\n")
            TR.capture_turn_checkpoint(run_dir, "run-sp", [folder], conversation_id=cid)
            (folder / "clash").unlink()
            (folder / "clash").mkdir()
            (folder / "clash" / "stuck.bin").write_bytes(b"keep-me-inside-clash\n")
            shutil.rmtree(folder / "dir2file")
            (folder / "dir2file").write_bytes(b"keep-me-as-file\n")
            _write_events(run_dir / "events.jsonl", [
                {"run_id": "run-sp", "act": "user", "text": "互换失败"},
                *_file_receipts("run-sp", folder, "clash", "clash/stuck.bin", "dir2file/inner.txt", "dir2file"),
            ])

            orig_store = TR._store_blob_from_file

            def _fail_swap_backups(rdir, src):
                if Path(src).name in {"stuck.bin", "dir2file"}:
                    raise OSError(errno.EIO, "injected backup I/O failure")
                return orig_store(rdir, src)

            with patch.object(TR, "_store_blob_from_file", side_effect=_fail_swap_backups):
                rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(rw_code, 200, rw_res)
            fb = rw_res["fileRollback"]
            self.assertEqual(fb["status"], "partial", fb)
            # Both unbacked files AND their dependent restores must be skipped cleanly!
            self.assertEqual(fb["restored"], [])
            self.assertEqual(fb["removed"], [])
            self.assertIn("clash/stuck.bin", fb["skipped"])
            self.assertIn("clash", fb["skipped"])
            self.assertIn("dir2file", fb["skipped"])
            self.assertIn("dir2file/inner.txt", fb["skipped"])
            self.assertEqual((folder / "clash" / "stuck.bin").read_bytes(), b"keep-me-inside-clash\n")
            self.assertEqual((folder / "dir2file").read_bytes(), b"keep-me-as-file\n")

    def test_p0_01_crash_recovery_points_and_legacy_missing_backup(self):
        """P0-01: Simulate crash after backup (preparing), after events_committed, mid-execution, and legacy missing backup."""
        # Subtest A: Crash after backup (preparing manifest left behind) -> undo rejected cleanly, retry rewind succeeds
        with self.subTest(case="crash_after_backup_preparing"):
            cid, run_dir = self._create_thread("P0-01-Preparing")
            folder = self.root / "crash-prep"
            folder.mkdir()
            (folder / "a.txt").write_bytes(b"v0\n")
            TR.capture_turn_checkpoint(run_dir, "run-prep", [folder], conversation_id=cid)
            (folder / "a.txt").write_bytes(b"v1\n")
            _write_events(run_dir / "events.jsonl", [
                {"run_id": "run-prep", "act": "user", "text": "准备崩溃"},
                *_file_receipts("run-prep", folder, "a.txt"),
            ])

            # Manually create a preparing manifest (simulating power loss before events truncation)
            prep_id = "aaaa1111bbbb2222"
            prep_dir = run_dir / "rewind-backups" / prep_id
            prep_dir.mkdir(parents=True, exist_ok=True)
            (prep_dir / "manifest.json").write_text(
                json.dumps({
                    "version": 2,
                    "rewindId": prep_id,
                    "status": "preparing",
                    "undone": False,
                    "fileChanges": [],
                }),
                encoding="utf-8",
            )
            uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": prep_id})
            self.assertEqual(uc, 409, ur)
            self.assertEqual(ur["code"], "rewind_not_committed")
            self.assertEqual((folder / "a.txt").read_bytes(), b"v1\n")

            # Retrying rewind executes cleanly once!
            rc, rr = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(rc, 200, rr)
            self.assertEqual((folder / "a.txt").read_bytes(), b"v0\n")

        # Subtest B: Mid-execution crash after events_committed (file 1 mutated, file 2 untouched) + restart recovery
        with self.subTest(case="crash_mid_execution_events_committed"):
            cid, run_dir = self._create_thread("P0-01-MidExec")
            folder = self.root / "crash-mid"
            folder.mkdir()
            (folder / "f1.txt").write_bytes(b"f1-v0\n")
            (folder / "f2.txt").write_bytes(b"f2-v0\n")
            TR.capture_turn_checkpoint(run_dir, "run-mid", [folder], conversation_id=cid)
            (folder / "f1.txt").write_bytes(b"f1-v1\n")
            (folder / "f2.txt").write_bytes(b"f2-v1\n")
            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "run-prev", "act": "user", "text": "前轮"},
                    {"run_id": "run-mid", "act": "user", "text": "中断轮"},
                    *_file_receipts("run-mid", folder, "f1.txt", "f2.txt"),
                ],
            )
            gen_before = TR._current_generation(run_dir / "events.jsonl")

            # Simulate crash after f1 was rolled back to f1-v0, BEFORE f2 was touched (f2 still f2-v1)
            def _crash_mid_exec(rdir, plans, early):
                (folder / "f1.txt").write_bytes(b"f1-v0\n")
                raise RuntimeError("power loss mid workspace rollback")

            with patch.object(TR, "_execute_workspaces_rollback", side_effect=_crash_mid_exec):
                c_crash, _ = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c_crash, 202)

            # Retry with original expectedGeneration must NOT double-rewind!
            c_retry, r_retry = self.call("POST", f"/{cid}/rewind", {"expectedGeneration": gen_before})
            self.assertEqual(c_retry, 409, r_retry)
            self.assertEqual(r_retry["code"], "generation_conflict")

            # Locate events_committed manifest and recover cleanly via /rewind/undo
            committed_manifests = [
                json.loads(mf.read_text(encoding="utf-8"))
                for mf in (run_dir / "rewind-backups").glob("*/manifest.json")
                if json.loads(mf.read_text(encoding="utf-8")).get("status") == "events_committed"
            ]
            self.assertEqual(len(committed_manifests), 1)
            mid_rid = committed_manifests[0]["rewindId"]

            # Track writes during undo: f2.txt is already at f2-v1 so it should NOT be redundantly rewritten!
            written_in_undo: list[str] = []
            orig_awfb = TR._atomic_write_from_blob

            def _spy_awfb(rdir, dig, tgt, **kw):
                written_in_undo.append(Path(tgt).name)
                return orig_awfb(rdir, dig, tgt, **kw)

            with patch.object(TR, "_atomic_write_from_blob", side_effect=_spy_awfb):
                u_code, u_res = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": mid_rid})
            self.assertEqual(u_code, 200, u_res)
            self.assertEqual(u_res["warnings"], [])
            self.assertEqual(written_in_undo, ["f1.txt"])
            self.assertEqual((folder / "f1.txt").read_bytes(), b"f1-v1\n")
            self.assertEqual((folder / "f2.txt").read_bytes(), b"f2-v1\n")
            self.assertIn("中断轮", (run_dir / "events.jsonl").read_text(encoding="utf-8"))

        # Subtest C: Legacy v1 manifest already missing backup (afterSkipped=True, afterBlob=None) -> honest report, zero secondary damage
        with self.subTest(case="legacy_missing_backup_manifest_no_secondary_damage"):
            cid, run_dir = self._create_thread("P0-01-LegacyMissing")
            folder = self.root / "legacy-missing"
            folder.mkdir()
            (folder / "survivor.txt").write_bytes(b"restored-before-turn-v0\n")
            ev_path = run_dir / "events.jsonl"
            _write_events(ev_path, [{"run_id": "run-prev", "act": "user", "text": "前轮"}])
            _, total, meta = EI.page(ev_path, limit=1, tail=True, background_verify=False)
            post_gen = str(meta.get("generation") or "empty")
            post_size = ev_path.stat().st_size

            legacy_id = "1234567890abcdef"
            bk_dir = run_dir / "rewind-backups" / legacy_id
            bk_dir.mkdir(parents=True, exist_ok=True)
            (bk_dir / "events.jsonl").write_text(
                ev_path.read_text(encoding="utf-8") + json.dumps({"seq": 2, "run_id": "run-old", "act": "user", "text": "旧撤回轮"}) + "\n",
                encoding="utf-8",
            )
            legacy_manifest = {
                "version": 1,
                "rewindId": legacy_id,
                "createdAt": 1700000100.0,
                "conversationId": cid,
                "rewoundRunId": "run-old",
                "cutOffset": post_size,
                "preRewindGeneration": post_gen,
                "postRewindGeneration": post_gen,
                "postRewindSize": post_size,
                "postRewindTotal": total,
                "hadEvents": True,
                "hadSession": False,
                "hadRuntime": False,
                "hadTaskMd": False,
                "threadMeta": {},
                "fileChanges": [
                    {
                        "root": str(folder),
                        "entries": [
                            {
                                "rel": "large.bin",
                                "action": "removed",
                                "existedBeforeRollback": True,
                                "afterBlob": None,
                                "afterSize": SIZE_20M_PLUS_1,
                                "afterMode": 0o644,
                                "afterSkipped": True,
                            },
                            {
                                "rel": "survivor.txt",
                                "action": "restored",
                                "existedBeforeRollback": False,
                                "afterBlob": None,
                                "afterSize": 0,
                                "afterMode": None,
                            },
                        ],
                    }
                ],
                "forkUpdates": [],
                "status": "committed",
                "undone": False,
            }
            (bk_dir / "manifest.json").write_text(json.dumps(legacy_manifest, ensure_ascii=False), encoding="utf-8")

            uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": legacy_id})
            self.assertEqual(uc, 409, ur)
            self.assertEqual(ur["code"], "rewind_undo_backup_missing")
            self.assertTrue(ur.get("legacyMissingBackup"))
            self.assertIn("large.bin", ur.get("error", ""))
            # Zero secondary damage: survivor.txt NOT deleted, events.jsonl unchanged, manifest NOT consumed!
            self.assertTrue((folder / "survivor.txt").exists())
            self.assertEqual((folder / "survivor.txt").read_bytes(), b"restored-before-turn-v0\n")
            self.assertNotIn("旧撤回轮", ev_path.read_text(encoding="utf-8"))
            self.assertFalse(json.loads((bk_dir / "manifest.json").read_text(encoding="utf-8")).get("undone"))

    # ==================================================================
    # P0-02: Attribution, concurrency, shared dirs vs worktrees, undo conflict pre-check
    # ==================================================================

    def test_p0_02_repro_a_rewind_preserves_other_session_and_post_turn_edits(self):
        """P0-02 Repro A: Rewinding Session A must not delete Session B's file or clobber B's edit to own.txt."""
        with self.subTest(case="other_session_file_untouched"):
            cid_a, run_dir_a = self._create_thread("P0-02A-SessionA")
            folder = self.root / "shared-plain-dir"
            folder.mkdir()
            old_own = b"own-v0\n"
            new_own = b"own-v1-by-A\n"
            (folder / "own.txt").write_bytes(old_own)
            res_a, ws_a = self._bind_folder(cid_a, folder, "res-shared-a")

            run_id_a = "run-a-1"
            TR.capture_turn_checkpoint(run_dir_a, run_id_a, [folder], conversation_id=cid_a)
            self._record_verified_write(cid_a, res_a, ws_a, run_id_a, "op-a-write-own", "own.txt", old_own, new_own)
            (folder / "other-session.txt").write_text("created-by-session-B-unique\n", encoding="utf-8")

            _write_events(
                run_dir_a / "events.jsonl",
                [
                    {"run_id": run_id_a, "act": "run_config", "crew": "l0"},
                    {"run_id": run_id_a, "act": "user", "text": "编辑 own.txt"},
                    {"run_id": run_id_a, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "own.txt"}},
                    {"run_id": run_id_a, "act": "end", "status": "success", "turns": 1},
                ],
            )

            code, res = self.call("POST", f"/{cid_a}/rewind", {"restoreFiles": True})
            self.assertEqual(code, 200, res)
            self.assertEqual((folder / "own.txt").read_bytes(), old_own, res)
            self.assertTrue((folder / "other-session.txt").exists(), res["fileRollback"])
            self.assertEqual((folder / "other-session.txt").read_text(encoding="utf-8"), "created-by-session-B-unique\n")
            self.assertEqual(res["fileRollback"]["status"], "partial")
            self.assertIn("other-session.txt", res["fileRollback"]["skipped"])

        with self.subTest(case="own_file_modified_later_by_session_b"):
            cid_a2, run_dir_a2 = self._create_thread("P0-02A-PostTurnEdit")
            folder2 = self.root / "shared-plain-dir-2"
            folder2.mkdir()
            old_own = b"own-v0\n"
            new_own = b"own-v1-by-A\n"
            (folder2 / "own.txt").write_bytes(old_own)
            res_a2, ws_a2 = self._bind_folder(cid_a2, folder2, "res-shared-a2")

            run_id_a2 = "run-a-2"
            TR.capture_turn_checkpoint(run_dir_a2, run_id_a2, [folder2], conversation_id=cid_a2)
            self._record_verified_write(cid_a2, res_a2, ws_a2, run_id_a2, "op-a2-write-own", "own.txt", old_own, new_own)
            (folder2 / "own.txt").write_bytes(b"own-v2-edited-by-session-B\n")

            _write_events(
                run_dir_a2 / "events.jsonl",
                [
                    {"run_id": run_id_a2, "act": "run_config", "crew": "l0"},
                    {"run_id": run_id_a2, "act": "user", "text": "编辑 own.txt"},
                    {"run_id": run_id_a2, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "own.txt"}},
                    {"run_id": run_id_a2, "act": "end", "status": "success", "turns": 1},
                ],
            )

            code2, res2 = self.call("POST", f"/{cid_a2}/rewind", {"restoreFiles": True})
            self.assertEqual(code2, 200, res2)
            self.assertEqual((folder2 / "own.txt").read_bytes(), b"own-v2-edited-by-session-B\n", res2["fileRollback"])
            self.assertEqual(res2["fileRollback"]["status"], "partial", res2["fileRollback"])
            self.assertIn("own.txt", res2["fileRollback"]["skipped"])

    def test_p0_02_repro_b_undo_preserves_manual_post_rewind_edits(self):
        """P0-02 Repro B: Manual edits after rewind (with no new messages) must block undo and stay intact."""
        cid, run_dir = self._create_thread("P0-02B-ManualEdits")
        folder = self.root / "manual-edit-dir"
        folder.mkdir()
        (folder / "edit.txt").write_text("V0\n", encoding="utf-8")
        (folder / "deleted.txt").write_text("D0\n", encoding="utf-8")

        run_id = "run-b-1"
        TR.capture_turn_checkpoint(run_dir, run_id, [folder], conversation_id=cid)
        (folder / "edit.txt").write_text("V1\n", encoding="utf-8")
        (folder / "deleted.txt").unlink()

        _write_events(
            run_dir / "events.jsonl",
            [
                {"run_id": "run-b-0", "act": "user", "text": "前置轮"},
                {"run_id": "run-b-0", "act": "end", "status": "success"},
                {"run_id": run_id, "act": "run_config", "crew": "l0"},
                {"run_id": run_id, "act": "user", "text": "修改 edit.txt 并删除 deleted.txt"},
                *_file_receipts(run_id, folder, "edit.txt", "deleted.txt"),
                {"run_id": run_id, "act": "end", "status": "success"},
            ],
        )

        rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(rw_code, 200, rw_res)
        self.assertEqual((folder / "edit.txt").read_text(encoding="utf-8"), "V0\n")
        self.assertEqual((folder / "deleted.txt").read_text(encoding="utf-8"), "D0\n")
        rewind_id = rw_res["rewindId"]
        events_after_rewind = (run_dir / "events.jsonl").read_text(encoding="utf-8")

        # User manually edits both restored files WITHOUT sending any new chat message
        (folder / "edit.txt").write_text("MANUAL-E\n", encoding="utf-8")
        (folder / "deleted.txt").write_text("MANUAL-D\n", encoding="utf-8")

        u_code, u_res = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(u_code, 409, u_res)
        self.assertEqual(u_res.get("code"), "rewind_undo_file_conflict", u_res)
        self.assertNotEqual(u_res.get("code"), "rewind_undo_expired")
        self.assertEqual(sorted(u_res.get("conflictPaths") or []), ["deleted.txt", "edit.txt"])
        self.assertEqual((folder / "edit.txt").read_text(encoding="utf-8"), "MANUAL-E\n")
        self.assertTrue((folder / "deleted.txt").exists())
        self.assertEqual((folder / "deleted.txt").read_text(encoding="utf-8"), "MANUAL-D\n")
        self.assertEqual((run_dir / "events.jsonl").read_text(encoding="utf-8"), events_after_rewind)
        mf = json.loads((run_dir / "rewind-backups" / rewind_id / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(mf.get("undone"))

    def test_p0_02_save_between_plan_and_write_caught_before_disk_mutation(self):
        """P0-02: An external save injected between planning and disk mutation must be caught and preserved."""
        for kind in ("git", "plain"):
            with self.subTest(workspace_kind=kind):
                cid, run_dir = self._create_thread(f"P0-02-PostPlanSave-{kind}")
                folder = self.root / f"post-plan-{kind}"
                folder.mkdir()
                (folder / "own.txt").write_bytes(b"v0-12345\n")
                (folder / "clean.txt").write_bytes(b"c0\n")
                if kind == "git":
                    _init_git_repo(folder)
                    _run_git(folder, "add", ".")
                    _run_git(folder, "commit", "-m", "init")
                res_obj, ws_obj = self._bind_folder(cid, folder, f"res-pp-{kind}")
                run_id = f"run-pp-{kind}"
                TR.capture_turn_checkpoint(run_dir, run_id, [folder], conversation_id=cid)
                self._record_verified_write(cid, res_obj, ws_obj, run_id, f"op-own-{kind}", "own.txt", b"v0-12345\n", b"v1-agent\n")
                self._record_verified_write(cid, res_obj, ws_obj, run_id, f"op-clean-{kind}", "clean.txt", b"c0\n", b"c1\n")
                _write_events(
                    run_dir / "events.jsonl",
                    [
                        {"run_id": run_id, "act": "user", "text": "编辑两个文件"},
                        {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "own.txt"}},
                        {"run_id": run_id, "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "clean.txt"}},
                        {"run_id": run_id, "act": "end", "status": "success"},
                    ],
                )

                orig_exec = TR._execute_workspaces_rollback

                def _inject_external_save_before_exec(rdir, plans, early):
                    # Inject a SAME-LENGTH external edit to own.txt right after planning completes!
                    (folder / "own.txt").write_bytes(b"v2-EXACT\n")
                    return orig_exec(rdir, plans, early)

                with patch.object(TR, "_execute_workspaces_rollback", side_effect=_inject_external_save_before_exec):
                    c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})

                self.assertEqual(c, 200, r)
                fb = r["fileRollback"]
                self.assertEqual(fb["status"], "partial", fb)
                self.assertEqual(fb["restored"], ["clean.txt"])
                self.assertIn("own.txt", fb["skipped"])
                # Post-plan external save preserved byte-for-byte; clean.txt rolled back!
                self.assertEqual((folder / "own.txt").read_bytes(), b"v2-EXACT\n")
                self.assertEqual((folder / "clean.txt").read_bytes(), b"c0\n")

                # Subsequent undo restores ONLY clean.txt and leaves own.txt untouched!
                uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r["rewindId"]})
                self.assertEqual(uc, 200, ur)
                self.assertEqual(ur["restoredFiles"], ["clean.txt"])
                self.assertEqual((folder / "clean.txt").read_bytes(), b"c1\n")
                self.assertEqual((folder / "own.txt").read_bytes(), b"v2-EXACT\n")

    def test_p0_02_shared_dir_two_sessions_and_two_independent_worktrees_and_git_features(self):
        """P0-02: Shared checkout (plain & Git), independent worktrees of same project, staging/untracked/rename/swap/dirty."""
        # Subtest A: Two real sessions sharing the SAME checkout directory (both plain and Git)
        for kind in ("plain", "git"):
            with self.subTest(case=f"two_sessions_shared_{kind}"):
                cid_a, run_dir_a = self._create_thread(f"Shared-{kind}-A")
                cid_b, run_dir_b = self._create_thread(f"Shared-{kind}-B")
                folder = self.root / f"shared-2sess-{kind}"
                folder.mkdir()
                (folder / "a.txt").write_bytes(b"a-v0\n")
                (folder / "shared.txt").write_bytes(b"s-v0\n")
                if kind == "git":
                    _init_git_repo(folder)
                    _run_git(folder, "add", ".")
                    _run_git(folder, "commit", "-m", "init")
                res_a, ws_a = self._bind_folder(cid_a, folder, f"res-{kind}-a")
                res_b, ws_b = self._bind_folder(cid_b, folder, f"res-{kind}-b")

                TR.capture_turn_checkpoint(run_dir_a, "run-a", [folder], conversation_id=cid_a)
                self._record_verified_write(cid_a, res_a, ws_a, "run-a", f"op-a1-{kind}", "a.txt", b"a-v0\n", b"a-v1\n")
                self._record_verified_write(cid_a, res_a, ws_a, "run-a", f"op-a2-{kind}", "shared.txt", b"s-v0\n", b"s-v1-A\n")
                _write_events(
                    run_dir_a / "events.jsonl",
                    [
                        {"run_id": "run-a", "act": "user", "text": "A改文件"},
                        {"run_id": "run-a", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "a.txt"}},
                        {"run_id": "run-a", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "shared.txt"}},
                        {"run_id": "run-a", "act": "end", "status": "success"},
                    ],
                )

                # Session B starts after Session A, creates b.txt and overwrites shared.txt
                TR.capture_turn_checkpoint(run_dir_b, "run-b", [folder], conversation_id=cid_b)
                self._record_verified_write(cid_b, res_b, ws_b, "run-b", f"op-b1-{kind}", "b.txt", None, b"b-created\n")
                self._record_verified_write(cid_b, res_b, ws_b, "run-b", f"op-b2-{kind}", "shared.txt", b"s-v1-A\n", b"s-v2-B\n")
                _write_events(
                    run_dir_b / "events.jsonl",
                    [
                        {"run_id": "run-b", "act": "user", "text": "B改文件"},
                        {"run_id": "run-b", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "b.txt"}},
                        {"run_id": "run-b", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "shared.txt"}},
                        {"run_id": "run-b", "act": "end", "status": "success"},
                    ],
                )

                # Rewind Session A -> ONLY a.txt rolled back; b.txt and Session B's shared.txt preserved!
                ca, ra = self.call("POST", f"/{cid_a}/rewind", {"restoreFiles": True})
                self.assertEqual(ca, 200, ra)
                self.assertEqual(ra["fileRollback"]["status"], "partial", ra["fileRollback"])
                self.assertEqual(ra["fileRollback"]["restored"], ["a.txt"])
                self.assertEqual(ra["fileRollback"]["removed"], [])
                self.assertIn("b.txt", ra["fileRollback"]["skipped"])
                self.assertIn("shared.txt", ra["fileRollback"]["skipped"])
                self.assertEqual((folder / "a.txt").read_bytes(), b"a-v0\n")
                self.assertEqual((folder / "b.txt").read_bytes(), b"b-created\n")
                self.assertEqual((folder / "shared.txt").read_bytes(), b"s-v2-B\n")

                # Rewind Session B -> removes b.txt and restores shared.txt to s-v1-A, leaving a.txt intact!
                cb, rb = self.call("POST", f"/{cid_b}/rewind", {"restoreFiles": True})
                self.assertEqual(cb, 200, rb)
                self.assertEqual(rb["fileRollback"]["restored"], ["shared.txt"])
                self.assertEqual(rb["fileRollback"]["removed"], ["b.txt"])
                self.assertFalse((folder / "b.txt").exists())
                self.assertEqual((folder / "shared.txt").read_bytes(), b"s-v1-A\n")
                self.assertEqual((folder / "a.txt").read_bytes(), b"a-v0\n")

        # Subtest B: Two independent Git worktrees of the SAME project -> completely independent!
        with self.subTest(case="two_independent_worktrees_same_project"):
            main_repo = self.root / "proj-main"
            main_repo.mkdir()
            _init_git_repo(main_repo)
            (main_repo / "app.py").write_bytes(b"app-v0\n")
            _run_git(main_repo, "add", ".")
            _run_git(main_repo, "commit", "-m", "initial")

            wt_a = self.root / "proj-wt-a"
            wt_b = self.root / "proj-wt-b"
            _run_git(main_repo, "worktree", "add", "-b", "feat-a", str(wt_a))
            _run_git(main_repo, "worktree", "add", "-b", "feat-b", str(wt_b))

            cid_a, run_dir_a = self._create_thread("WT-A")
            cid_b, run_dir_b = self._create_thread("WT-B")
            res_a, ws_a = self._bind_folder(cid_a, wt_a, "res-wt-a")
            res_b, ws_b = self._bind_folder(cid_b, wt_b, "res-wt-b")
            # Mark both threads under the same logical projectId!
            W.change_registry(lambda d: (
                d["threads"][cid_a].__setitem__("projectId", "proj-shared-1"),
                d["threads"][cid_b].__setitem__("projectId", "proj-shared-1"),
            ))

            TR.capture_turn_checkpoint(run_dir_a, "run-wta", [wt_a], conversation_id=cid_a)
            TR.capture_turn_checkpoint(run_dir_b, "run-wtb", [wt_b], conversation_id=cid_b)
            self._record_verified_write(cid_a, res_a, ws_a, "run-wta", "op-wta", "app.py", b"app-v0\n", b"app-from-A\n")
            self._record_verified_write(cid_b, res_b, ws_b, "run-wtb", "op-wtb", "app.py", b"app-v0\n", b"app-from-B\n")
            _write_events(
                run_dir_a / "events.jsonl",
                [
                    {"run_id": "run-wta", "act": "user", "text": "WT A 改动"},
                    {"run_id": "run-wta", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "app.py"}},
                    {"run_id": "run-wta", "act": "end", "status": "success"},
                ],
            )
            _write_events(
                run_dir_b / "events.jsonl",
                [
                    {"run_id": "run-wtb", "act": "user", "text": "WT B 改动"},
                    {"run_id": "run-wtb", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "app.py"}},
                    {"run_id": "run-wtb", "act": "end", "status": "success"},
                ],
            )

            # Rewind WT A -> rolled_back cleanly, WT B completely untouched!
            ca, ra = self.call("POST", f"/{cid_a}/rewind", {"restoreFiles": True})
            self.assertEqual(ca, 200, ra)
            self.assertEqual(ra["fileRollback"]["status"], "rolled_back", ra["fileRollback"])
            self.assertEqual((wt_a / "app.py").read_bytes(), b"app-v0\n")
            self.assertEqual((wt_b / "app.py").read_bytes(), b"app-from-B\n")

        # Subtest C: Git staging area, pre-turn dirty, pre-turn untracked, external untracked, rename, and kind swap
        with self.subTest(case="git_staging_untracked_rename_swap_and_dirty"):
            cid, run_dir = self._create_thread("Git-Full-Features")
            repo = self.root / "git-full-feat"
            repo.mkdir()
            _init_git_repo(repo)
            (repo / "staged.py").write_bytes(b"staged-head\n")
            (repo / "dirty.py").write_bytes(b"dirty-head\n")
            (repo / "old_name.py").write_bytes(b"rename-body\n")
            (repo / "swap_node").write_bytes(b"swap-file-v0\n")
            _run_git(repo, "add", ".")
            _run_git(repo, "commit", "-m", "base")

            # Pre-turn user edits: staged, dirty, untracked
            (repo / "staged.py").write_bytes(b"user-staged-v1\n")
            _run_git(repo, "add", "staged.py")
            (repo / "dirty.py").write_bytes(b"user-dirty-v1\n")
            (repo / "pre_untracked.txt").write_bytes(b"user-pre-untracked\n")
            index_sha_before = _sha256_file(repo / ".git" / "index")

            self._bind_folder(cid, repo, "res-git-full")
            TR.capture_turn_checkpoint(run_dir, "run-gf", [repo], conversation_id=cid)

            # Turn performs: rename old_name.py -> new_name.py, swap_node file -> dir/child.txt
            (repo / "old_name.py").rename(repo / "new_name.py")
            (repo / "swap_node").unlink()
            (repo / "swap_node").mkdir()
            (repo / "swap_node" / "child.txt").write_bytes(b"swap-child\n")
            # External writer creates unattributed untracked file
            (repo / "external_untracked.txt").write_bytes(b"external-keep\n")

            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "run-gf", "act": "user", "text": "重命名与类型替换"},
                    {"run_id": "run-gf", "act": "tool", "tool": "rename_project_file", "state": "completed", "ok": True, "afterSha256": _sha256_file(repo / "new_name.py"), "args": {"old_path": "old_name.py", "new_path": "new_name.py"}},
                    {"run_id": "run-gf", "act": "tool", "tool": "delete_project_file", "state": "completed", "ok": True, "args": {"relative_path": "swap_node"}},
                    {"run_id": "run-gf", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "afterSha256": _sha256_file(repo / "swap_node" / "child.txt"), "args": {"relative_path": "swap_node/child.txt"}},
                    {"run_id": "run-gf", "act": "end", "status": "success"},
                ],
            )

            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            fb = r["fileRollback"]
            self.assertEqual(fb["status"], "partial", fb)
            self.assertEqual(sorted(fb["restored"]), ["old_name.py", "swap_node"])
            self.assertEqual(sorted(fb["removed"]), ["new_name.py", "swap_node/child.txt"])
            self.assertEqual(fb["skipped"], ["external_untracked.txt"])

            # Verify staging area, dirty, pre-turn untracked, and external untracked all intact!
            self.assertEqual(_sha256_file(repo / ".git" / "index"), index_sha_before)
            self.assertEqual((repo / "staged.py").read_bytes(), b"user-staged-v1\n")
            self.assertEqual((repo / "dirty.py").read_bytes(), b"user-dirty-v1\n")
            self.assertEqual((repo / "pre_untracked.txt").read_bytes(), b"user-pre-untracked\n")
            self.assertEqual((repo / "external_untracked.txt").read_bytes(), b"external-keep\n")
            self.assertEqual((repo / "old_name.py").read_bytes(), b"rename-body\n")
            self.assertFalse((repo / "new_name.py").exists())
            self.assertTrue((repo / "swap_node").is_file())
            self.assertEqual((repo / "swap_node").read_bytes(), b"swap-file-v0\n")

            # Undo restores rename & swap without touching external_untracked.txt or index!
            uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r["rewindId"]})
            self.assertEqual(uc, 200, ur)
            self.assertEqual(_sha256_file(repo / ".git" / "index"), index_sha_before)
            self.assertFalse((repo / "old_name.py").exists())
            self.assertEqual((repo / "new_name.py").read_bytes(), b"rename-body\n")
            self.assertTrue((repo / "swap_node").is_dir())
            self.assertEqual((repo / "swap_node" / "child.txt").read_bytes(), b"swap-child\n")
            self.assertEqual((repo / "external_untracked.txt").read_bytes(), b"external-keep\n")

    def test_p0_02_cli_attribution_valid_vs_incomplete_and_observed_not_trusted_alone(self):
        """P0-02: CLI rewind works with valid tool+change evidence; observed/imported/bash-only files are preserved."""
        # Subtest A: CLI turn with valid edit_file tool + cli_turn snapshot containing bystander & imported files
        with self.subTest(case="cli_valid_and_bystander_observed"):
            cid, run_dir = self._create_thread("CLI-Valid-Attr")
            folder = self.root / "cli-attr-dir"
            folder.mkdir()
            (folder / "cli_own.py").write_bytes(b"own = 0\n")
            res_c, ws_c = self._bind_folder(cid, folder, "res-cli-1")
            W.change_registry(lambda d: d["threads"][cid].__setitem__(
                "engineBinding", {"kind": "cli", "engine": "codex", "externalSessionId": "ext-1"}
            ))

            TR.capture_turn_checkpoint(run_dir, "cli-r1", [folder], conversation_id=cid)
            (folder / "cli_own.py").write_bytes(b"own = 1\n")
            (folder / "bystander.txt").write_bytes(b"from-other-writer\n")
            (folder / "imported_doc.txt").write_bytes(b"copied-in-doc\n")

            # record_external_cli_changes records whole-dir observed_during_action + imported
            CH.record_external_cli_changes(
                cid,
                res_c,
                ws_c,
                run_id="cli-r1",
                action_id="act-cli-1",
                engine="codex",
                files_diff=[
                    {"path": "cli_own.py", "beforeBytes": b"own = 0\n", "afterBytes": b"own = 1\n"},
                    {"path": "bystander.txt", "beforeBytes": None, "afterBytes": b"from-other-writer\n"},
                    {"path": "imported_doc.txt", "status": "imported", "imported": True, "beforeBytes": None, "afterBytes": b"copied-in-doc\n"},
                ],
            )
            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "cli-r1", "act": "run_config", "crew": "cli", "engine": "codex"},
                    {"run_id": "cli-r1", "act": "user", "text": "CLI 修改 cli_own.py"},
                    {"run_id": "cli-r1", "act": "tool", "tool": "edit_file", "state": "completed", "ok": True, "args": {"file_path": "cli_own.py"}},
                    {"run_id": "cli-r1", "act": "end", "status": "success"},
                ],
            )

            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            fb = r["fileRollback"]
            self.assertEqual(fb["status"], "partial", fb)
            # cli_own.py IS rolled back; bystander.txt & imported_doc.txt are PRESERVED!
            self.assertEqual(fb["restored"], ["cli_own.py"])
            self.assertEqual(fb["removed"], [])
            self.assertIn("bystander.txt", fb["skipped"])
            self.assertIn("imported_doc.txt", fb["skipped"])
            self.assertEqual((folder / "cli_own.py").read_bytes(), b"own = 0\n")
            self.assertEqual((folder / "bystander.txt").read_bytes(), b"from-other-writer\n")
            self.assertEqual((folder / "imported_doc.txt").read_bytes(), b"copied-in-doc\n")
            self.assertTrue(r["cliSessionReset"])

        # Subtest B: CLI turn with incomplete evidence (only bash tool, no explicit file-write tool events)
        with self.subTest(case="cli_incomplete_evidence_preserves_files"):
            cid, run_dir = self._create_thread("CLI-Incomplete-Attr")
            folder = self.root / "cli-bash-dir"
            folder.mkdir()
            (folder / "note.txt").write_bytes(b"before\n")
            self._bind_folder(cid, folder, "res-cli-2")
            W.change_registry(lambda d: d["threads"][cid].__setitem__(
                "engineBinding", {"kind": "cli", "engine": "claude", "externalSessionId": "ext-2"}
            ))

            TR.capture_turn_checkpoint(run_dir, "cli-r2", [folder], conversation_id=cid)
            (folder / "note.txt").write_bytes(b"shell-modified\n")
            (folder / "generated.txt").write_bytes(b"shell-created\n")
            _write_events(
                run_dir / "events.jsonl",
                [
                    {"run_id": "cli-r2", "act": "run_config", "crew": "cli", "engine": "claude"},
                    {"run_id": "cli-r2", "act": "user", "text": "跑脚本"},
                    {"run_id": "cli-r2", "act": "tool", "tool": "bash", "state": "completed", "ok": True, "args": {"command": "echo hi"}},
                    {"run_id": "cli-r2", "act": "end", "status": "success"},
                ],
            )

            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            fb = r["fileRollback"]
            self.assertEqual(fb["status"], "partial", fb)
            self.assertEqual(fb["restored"], [])
            self.assertEqual(fb["removed"], [])
            self.assertEqual(sorted(fb["skipped"]), ["generated.txt", "note.txt"])
            self.assertTrue(fb["warnings"])
            self.assertEqual((folder / "note.txt").read_bytes(), b"shell-modified\n")
            self.assertEqual((folder / "generated.txt").read_bytes(), b"shell-created\n")
            # Chat rewound and undo path intact!
            self.assertEqual(r["remainingTurns"], 0)
            self.assertTrue(r["rewindId"])
            uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r["rewindId"]})
            self.assertEqual(uc, 200, ur)

    def test_p0_02_undo_edge_cases_same_length_recreated_mode_new_message_legacy_and_retry(self):
        """P0-02: Undo detects same-length/same-mtime edit, recreated deleted path, POSIX mode change, new-message 409, and legacy manifests."""
        # Subtest A: Same-length & identical-mtime edit + recreated removed path + clean retry after user reverts
        with self.subTest(case="same_length_same_mtime_recreated_and_retry"):
            cid, run_dir = self._create_thread("Undo-SameLen-Recreate")
            folder = self.root / "undo-samelen"
            folder.mkdir()
            (folder / "same.txt").write_bytes(b"AAAA\n")
            TR.capture_turn_checkpoint(run_dir, "run-sl", [folder], conversation_id=cid)
            (folder / "same.txt").write_bytes(b"BBBB\n")
            (folder / "added.txt").write_bytes(b"new-in-turn\n")
            _write_events(run_dir / "events.jsonl", [
                {"run_id": "run-sl", "act": "user", "text": "编辑与新增"},
                *_file_receipts("run-sl", folder, "same.txt", "added.txt"),
            ])

            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            rid = r["rewindId"]
            self.assertEqual((folder / "same.txt").read_bytes(), b"AAAA\n")
            self.assertFalse((folder / "added.txt").exists())

            # 1) Same-length edit with FORCED IDENTICAL mtime!
            orig_st = (folder / "same.txt").stat()
            (folder / "same.txt").write_bytes(b"XXXX\n")
            os.utime(folder / "same.txt", ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            # 2) User recreates a brand-new file at the path rewind removed!
            (folder / "added.txt").write_bytes(b"user-recreated-file\n")

            uc1, ur1 = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rid})
            self.assertEqual(uc1, 409, ur1)
            self.assertEqual(ur1["code"], "rewind_undo_file_conflict")
            self.assertEqual(sorted(ur1["conflictPaths"]), ["added.txt", "same.txt"])
            self.assertEqual((folder / "same.txt").read_bytes(), b"XXXX\n")
            self.assertEqual((folder / "added.txt").read_bytes(), b"user-recreated-file\n")

            # User moves away manual edits and retries -> undo succeeds cleanly!
            (folder / "same.txt").write_bytes(b"AAAA\n")
            (folder / "added.txt").unlink()
            uc2, ur2 = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rid})
            self.assertEqual(uc2, 200, ur2)
            self.assertEqual((folder / "same.txt").read_bytes(), b"BBBB\n")
            self.assertEqual((folder / "added.txt").read_bytes(), b"new-in-turn\n")

        # Subtest B: Real new message still returns 409 / rewind_undo_expired (distinct from file conflict!)
        with self.subTest(case="new_message_still_returns_rewind_undo_expired"):
            cid, run_dir = self._create_thread("Undo-NewMsg")
            folder = self.root / "undo-newmsg"
            folder.mkdir()
            (folder / "f.txt").write_bytes(b"v0\n")
            TR.capture_turn_checkpoint(run_dir, "run-nm", [folder], conversation_id=cid)
            (folder / "f.txt").write_bytes(b"v1\n")
            ev_path = run_dir / "events.jsonl"
            _write_events(ev_path, [
                {"run_id": "run-0", "act": "user", "text": "旧轮"},
                {"run_id": "run-nm", "act": "user", "text": "撤回轮"},
                *_file_receipts("run-nm", folder, "f.txt"),
            ])
            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            with ev_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps({"seq": 9, "run_id": "run-new", "act": "user", "text": "新消息"}) + "\n")
            uc, ur = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": r["rewindId"]})
            self.assertEqual(uc, 409, ur)
            self.assertEqual(ur["code"], "rewind_undo_expired")

        # Subtest C: Legacy v1 manifest (no postRewindState) — auto-restores with matching checkpoint, blocks on edit or missing checkpoint
        with self.subTest(case="legacy_v1_manifest_safe_handling"):
            cid, run_dir = self._create_thread("Undo-LegacyV1")
            folder = self.root / "undo-legacy-v1"
            folder.mkdir()
            (folder / "a.txt").write_bytes(b"V0\n")
            TR.capture_turn_checkpoint(run_dir, "run-leg", [folder], conversation_id=cid)
            (folder / "a.txt").write_bytes(b"V1\n")
            _write_events(run_dir / "events.jsonl", [
                {"run_id": "run-leg", "act": "user", "text": "旧格式"},
                *_file_receipts("run-leg", folder, "a.txt"),
            ])
            c, r = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
            self.assertEqual(c, 200, r)
            rid = r["rewindId"]

            # Convert manifest to v1 legacy shape (strip postRewindState, expectedPostRewindState, appliedFileChanges)
            mf_path = run_dir / "rewind-backups" / rid / "manifest.json"
            mf = json.loads(mf_path.read_text(encoding="utf-8"))
            mf["version"] = 1
            mf.pop("appliedFileChanges", None)
            mf.pop("plannedFileChanges", None)
            for ws_rec in mf["fileChanges"]:
                for ent in ws_rec["entries"]:
                    ent.pop("postRewindState", None)
                    ent.pop("expectedPostRewindState", None)
            mf_path.write_text(json.dumps(mf, ensure_ascii=False), encoding="utf-8")

            # 1) User edits a.txt -> legacy manifest reconstructs expected state from checkpoint & BLOCKS!
            (folder / "a.txt").write_bytes(b"MANUAL\n")
            uc_blk, ur_blk = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rid})
            self.assertEqual(uc_blk, 409, ur_blk)
            self.assertEqual(ur_blk["code"], "rewind_undo_file_conflict")
            self.assertEqual((folder / "a.txt").read_bytes(), b"MANUAL\n")

            # 2) Restore V0 on disk, then prune checkpoint -> unverifiable legacy manifest MUST fail closed!
            (folder / "a.txt").write_bytes(b"V0\n")
            cp_file = next((run_dir / "rewind-checkpoints").glob("*.json"))
            cp_bytes = cp_file.read_bytes()
            cp_file.unlink()
            uc_unv, ur_unv = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rid})
            self.assertEqual(uc_unv, 409, ur_unv)
            self.assertEqual(ur_unv["code"], "rewind_undo_file_conflict")
            self.assertEqual(ur_unv["conflicts"][0]["reason"], "legacy_state_unverifiable")

            # 3) Restore checkpoint while disk still equals V0 -> legacy manifest reliably auto-restores!
            cp_file.write_bytes(cp_bytes)
            uc_ok, ur_ok = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rid})
            self.assertEqual(uc_ok, 200, ur_ok)
            self.assertEqual((folder / "a.txt").read_bytes(), b"V1\n")

        # Subtest D: POSIX mode-bit change detection in _path_state_matches
        with self.subTest(case="posix_mode_conflict_detection"):
            with patch.object(TR, "_IS_WINDOWS", False):
                ok_same, _ = TR._path_state_matches(
                    {"exists": True, "kind": "file", "sha256": "abc", "size": 3, "mode": 0o644},
                    {"exists": True, "kind": "file", "sha256": "abc", "size": 3, "mode": 0o644},
                )
                self.assertTrue(ok_same)
                ok_diff, reason = TR._path_state_matches(
                    {"exists": True, "kind": "file", "sha256": "abc", "size": 3, "mode": 0o755},
                    {"exists": True, "kind": "file", "sha256": "abc", "size": 3, "mode": 0o644},
                )
                self.assertFalse(ok_diff)
                self.assertEqual(reason, "mode_changed")

    def test_p0_02_mixed_conflict_and_clean_paths_full_state_consistency(self):
        """P0-02: Mixed conflict + clean paths verify disk, events, session, runtime, lastDiffSummary, and manifest consistency."""
        cid, run_dir = self._create_thread("Mixed-State-Consistency")
        repo = self.root / "mixed-git-repo"
        repo.mkdir()
        _init_git_repo(repo)
        (repo / "clean.py").write_bytes(b"clean = 0\n")
        (repo / "conflict.py").write_bytes(b"conflict = 0\n")
        _run_git(repo, "add", ".")
        _run_git(repo, "commit", "-m", "init")
        res_m, ws_m = self._bind_folder(cid, repo, "res-mixed")

        ev_path = run_dir / "events.jsonl"
        sess_path = run_dir / "session.json"
        rt_path = run_dir / "runtime.json"

        turn1_events = [
            {"run_id": "r1", "act": "user", "text": "第一轮"},
            {"run_id": "r1", "act": "say", "role": "executor", "turn": 1, "text": "第一轮答复"},
            {"run_id": "r1", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, turn1_events)
        sess_t1 = {
            "id": cid,
            "run_id": "r1",
            "status": "success",
            "task": "第一轮",
            "final": "第一轮答复",
            "msgs": [{"role": "user", "content": "第一轮"}, {"role": "assistant", "content": "第一轮答复"}],
        }
        sess_path.write_text(json.dumps(sess_t1, ensure_ascii=False), encoding="utf-8")

        TR.capture_turn_checkpoint(run_dir, "r2", [repo], session_path=sess_path, conversation_id=cid)
        self._record_verified_write(cid, res_m, ws_m, "r2", "op-m1", "clean.py", b"clean = 0\n", b"clean = 1\n")
        self._record_verified_write(cid, res_m, ws_m, "r2", "op-m2", "conflict.py", b"conflict = 0\n", b"conflict = 1\n")
        # External writer modifies conflict.py after turn 2!
        (repo / "conflict.py").write_bytes(b"conflict = 999 # external\n")

        turn2_events = [
            {"run_id": "r2", "act": "user", "text": "第二轮改两个文件"},
            {"run_id": "r2", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "clean.py"}},
            {"run_id": "r2", "act": "tool", "tool": "write_project_file", "state": "completed", "ok": True, "args": {"relative_path": "conflict.py"}},
            {"run_id": "r2", "act": "say", "role": "executor", "turn": 1, "text": "已修改"},
            {"run_id": "r2", "act": "end", "status": "success", "turns": 1},
        ]
        _write_events(ev_path, turn1_events + turn2_events)
        sess_t2 = {
            **sess_t1,
            "run_id": "r2",
            "task": "第二轮改两个文件",
            "final": "已修改",
            "msgs": sess_t1["msgs"] + [{"role": "user", "content": "第二轮改两个文件"}, {"role": "assistant", "content": "已修改"}],
        }
        sess_path.write_text(json.dumps(sess_t2, ensure_ascii=False), encoding="utf-8")
        rt_path.write_text(json.dumps({"run_id": "r2", "state": "success"}), encoding="utf-8")

        # 1) Partial rewind: clean.py rolled back, conflict.py preserved
        rw_code, rw_res = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(rw_code, 200, rw_res)
        rewind_id = rw_res["rewindId"]
        self.assertEqual(rw_res["fileRollback"]["status"], "partial")
        self.assertEqual(rw_res["fileRollback"]["restored"], ["clean.py"])
        self.assertEqual(rw_res["fileRollback"]["skipped"], ["conflict.py"])

        # Cross-check ALL 6 state surfaces after partial rewind!
        # (1) Disk
        self.assertEqual((repo / "clean.py").read_bytes(), b"clean = 0\n")
        self.assertEqual((repo / "conflict.py").read_bytes(), b"conflict = 999 # external\n")
        # (2) events.jsonl
        ev_rows_post = [json.loads(ln) for ln in ev_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(ev_rows_post), len(turn1_events))
        # (3) session.json
        self.assertEqual(json.loads(sess_path.read_text(encoding="utf-8")), sess_t1)
        # (4) runtime.json
        self.assertEqual(W.RT.status(run_dir)["state"], "idle")
        # (5) thread.lastDiffSummary (Git recomputed: ONLY conflict.py dirty, clean.py clean!)
        diff_post = W.registry()["threads"][cid].get("lastDiffSummary") or {}
        self.assertEqual(diff_post.get("filesChanged"), 1)
        self.assertEqual([f["path"] for f in diff_post.get("files") or []], ["conflict.py"])
        # (6) manifest.json
        mf = json.loads((run_dir / "rewind-backups" / rewind_id / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(mf["status"], "committed")
        self.assertFalse(mf["undone"])
        self.assertEqual([e["rel"] for ws in mf["appliedFileChanges"] for e in ws["entries"]], ["clean.py"])
        self.assertEqual(mf["skippedFileChanges"], ["conflict.py"])

        # 2) User now edits clean.py manually -> undo MUST reject atomically leaving ALL 6 surfaces unchanged!
        (repo / "clean.py").write_bytes(b"clean = 42 # manual\n")
        uc_blk, ur_blk = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(uc_blk, 409, ur_blk)
        self.assertEqual(ur_blk["code"], "rewind_undo_file_conflict")
        self.assertEqual(ur_blk["conflictPaths"], ["clean.py"])
        self.assertEqual((repo / "clean.py").read_bytes(), b"clean = 42 # manual\n")
        self.assertEqual((repo / "conflict.py").read_bytes(), b"conflict = 999 # external\n")
        self.assertEqual(len(ev_path.read_text(encoding="utf-8").splitlines()), len(turn1_events))
        self.assertEqual(json.loads(sess_path.read_text(encoding="utf-8")), sess_t1)
        self.assertEqual(W.RT.status(run_dir)["state"], "idle")
        self.assertFalse(json.loads((run_dir / "rewind-backups" / rewind_id / "manifest.json").read_text(encoding="utf-8"))["undone"])

        # 3) User reverts manual edit on clean.py and retries undo -> restores clean.py & events/session, NEVER touches conflict.py!
        (repo / "clean.py").write_bytes(b"clean = 0\n")
        uc_ok, ur_ok = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(uc_ok, 200, ur_ok)
        self.assertEqual(ur_ok["restoredFiles"], ["clean.py"])
        self.assertEqual((repo / "clean.py").read_bytes(), b"clean = 1\n")
        self.assertEqual((repo / "conflict.py").read_bytes(), b"conflict = 999 # external\n")
        self.assertEqual(len(ev_path.read_text(encoding="utf-8").splitlines()), len(turn1_events + turn2_events))
        self.assertEqual(json.loads(sess_path.read_text(encoding="utf-8")), sess_t2)
        self.assertTrue(json.loads((run_dir / "rewind-backups" / rewind_id / "manifest.json").read_text(encoding="utf-8"))["undone"])

        # 4) Chat-only rewind (restoreFiles=False) leaves all disk files untouched
        c_chat, r_chat = self.call("POST", f"/{cid}/rewind", {"restoreFiles": False})
        self.assertEqual(c_chat, 200, r_chat)
        self.assertEqual(r_chat["fileRollback"]["status"], "no_changes")
        self.assertEqual((repo / "clean.py").read_bytes(), b"clean = 1\n")
        self.assertEqual((repo / "conflict.py").read_bytes(), b"conflict = 999 # external\n")

        # 5) Bound workspace completed turn with zero writes + external file created -> external file preserved!
        cid_chat, run_dir_chat = self._create_thread("Bound-Chat-Only-Turn")
        chat_dir = self.root / "bound-chat-dir"
        chat_dir.mkdir()
        self._bind_folder(cid_chat, chat_dir, "res-chat-only")
        TR.capture_turn_checkpoint(run_dir_chat, "run-chat-1", [chat_dir], conversation_id=cid_chat)
        (chat_dir / "external_note.txt").write_bytes(b"written-by-user-during-chat\n")
        _write_events(
            run_dir_chat / "events.jsonl",
            [
                {"run_id": "run-chat-1", "act": "run_config", "crew": "l0"},
                {"run_id": "run-chat-1", "act": "user", "text": "纯问答不改文件"},
                {"run_id": "run-chat-1", "act": "say", "role": "executor", "turn": 1, "text": "仅解释代码"},
                {"run_id": "run-chat-1", "act": "end", "status": "success", "turns": 1},
            ],
        )
        c_ext, r_ext = self.call("POST", f"/{cid_chat}/rewind", {"restoreFiles": True})
        self.assertEqual(c_ext, 200, r_ext)
        self.assertEqual(r_ext["fileRollback"]["status"], "partial")
        self.assertIn("external_note.txt", r_ext["fileRollback"]["skipped"])
        self.assertEqual((chat_dir / "external_note.txt").read_bytes(), b"written-by-user-during-chat\n")


if __name__ == "__main__":
    unittest.main()
