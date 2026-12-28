"""Independent B07-B09 regression checks. All processes use temporary data roots."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from loop import change_history as H, change_ranges as R, index, workbench as W
from loop.engines import workspace_diff as WD
from tools import test_agent_code as A
from tools.test_conversations import ConversationFixture
from tools.test_p1_batch_d_headless import _clean_subprocess_env, _spawn_headless, _stop_proc, _wait_ready


class ReviewFiles(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def test_zero_watermark_survives_rebuild(self):
        repo = self.setup_code()
        cid = self.t["id"]
        rec = H.record_rewind_effect(cid, "first-rewind", "old", applied_file_changes=[
            dict(resourcePath=str(repo), path="x.txt", action="removed")])
        self.assertEqual(rec["maxSeqAtRewind"], 0)
        (repo / "x.txt").write_bytes(b"real new import\n")
        H.record_external_cli_changes(cid, self.r, self.ws, run_id="new", action_id="import", engine="agy",
            files_diff=[dict(path="x.txt", status="imported", afterBytes=b"real new import\n")])
        run_dir = self.root / cid
        run_dir.mkdir(exist_ok=True)
        (run_dir / "rewind-history.json").write_text(json.dumps({"rewinds": [rec]}), encoding="utf8")
        for i in range(3):
            if i == 1:
                with H.database() as db:
                    db.execute("DELETE FROM rewind_effects WHERE thread=?", (cid,))
                    db.execute("DELETE FROM ranges WHERE thread=?", (cid,))
                self.assertEqual(H.rebuild_rewind_effects(cid, run_dir), 1)
            self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"x.txt"})
            task = R.materialize(cid, self.r["id"], "task")
            self.assertEqual([f["path"] for f in task["files"]], ["x.txt"])

    def test_unreadable_subtree_and_root_both_directions(self):
        root = self.root / "plain"
        sub = root / "sub"
        sub.mkdir(parents=True)
        (sub / "keep").write_bytes(b"never removed")
        before = WD.snapshot_workspace_files(root)
        (root / "other").write_bytes(b"new")
        scan = os.scandir
        for denied in (sub, root):
            def guard(path):
                if Path(path) == denied:
                    raise PermissionError("offline")
                return scan(path)
            with patch.object(WD.os, "scandir", side_effect=guard):
                after = WD.snapshot_workspace_files(root, reference=before)
            for a, b in ((before, after), (after, before)):
                result = WD.diff_workspace_snapshots(a, b, root)
                self.assertTrue(result["incomplete"])
                self.assertIn("sub/keep", result["unverifiedPaths"])
                self.assertEqual([c["path"] for c in result["changes"]], ["other"] if denied == sub else [])

    def test_restored_mtime_with_reference(self):
        root = self.root / "plain"
        root.mkdir()
        file = root / "same"
        for n in (1024, 4200000):
            for marker in (b"A", b"B"):
                file.write_bytes(marker * n)
                os.utime(file, (1600000000, 1600000000))
                if marker == b"A":
                    before = WD.snapshot_workspace_files(root)
            after = WD.snapshot_workspace_files(root, reference=before)
            diff = WD.diff_workspace_snapshots(before, after, root, written_paths=["same"])
            self.assertFalse(diff["incomplete"])
            self.assertEqual([(c["path"], c["status"]) for c in diff["changes"]], [("same", "modified")])

    def test_overflow_history_seals_both_versions(self):
        repo = self.setup_code()
        cid = self.t["id"]
        root = self.root / "plain"
        root.mkdir()
        z = root / "z.txt"
        for name in ("a", "b"):
            (root / name).write_bytes(b"A" * 4194304)
        z.write_bytes(b"before\n")
        before = WD.snapshot_workspace_files(root)
        z.write_bytes(b"after\n")
        after = WD.snapshot_workspace_files(root, reference=before)
        z.write_bytes(b"other-editor\n")
        diff = WD.diff_workspace_snapshots(before, after, root)
        self.assertEqual(diff["summary"], "+1 -1")
        self.assertFalse(diff["incomplete"])
        (repo / "z.txt").write_bytes(z.read_bytes())
        row = H.record_external_cli_changes(cid, self.r, self.ws, run_id="edited", action_id="edited", engine="agy",
                                            files_diff=diff["changes"])
        summary = R.run_summary(cid, "edited", 0)
        self.assertEqual(summary["totals"], {"additions": 1, "deletions": 1, "uncounted": 0})
        with H.database() as db:
            entry = H.get_record(db, cid, row["id"])["files"][0]
        self.assertEqual(H.raw_content(entry["before"]), b"before\n")
        self.assertEqual(H.raw_content(entry["after"]), b"after\n")

    def test_unavailable_snapshot_body_marks_incomplete_and_refuses_late_edit(self):
        z = self.root / "z.txt"
        with patch.object(WD, "_WS_SNAP_CONTENT_BUDGET_BYTES", 0), patch.object(WD, "_WS_SNAP_SPILL_BUDGET_BYTES", 0):
            z.write_bytes(b"before\n")
            a = WD.snapshot_workspace_files(self.root)
            z.write_bytes(b"after\n")
            b = WD.snapshot_workspace_files(self.root, reference=a)
            d = WD.diff_workspace_snapshots(a, b, self.root)
            self.assertTrue(d["incomplete"])
            self.assertIn("z.txt", d["unverifiedPaths"])
            z.write_bytes(b"other\n")
            late = WD.diff_workspace_snapshots(a, b, self.root)
            self.assertTrue(late["incomplete"])
            self.assertFalse(late["changes"])

    def test_last_manual_chunk_completes_batch_and_notifies_all_paths_before_cleanup(self):
        repo = self.setup_code()
        cid = self.t["id"]
        index.atlas_pending(repo)
        items = [dict(path=f"{i}.txt", beforeBytes=None, afterBytes=b"body") for i in range(3)]
        args = dict(ident=cid, resource=self.r, ws=self.ws, run_id="resume", action_id="resume", engine="agy")

        def fail_second(i, n):
            if i == 1:
                raise RuntimeError("interrupted")

        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            H.record_external_cli_changes(**args, files_diff=items, chunk_size=1, on_chunk_before_commit=fail_second)
        H.record_external_cli_changes(**args, files_diff=items[1:2], chunk_index=1, total_chunks=3)
        with H.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cli_pending_plans").fetchone()[0], 1)
        with patch.object(index, "note_atlas_change", side_effect=OSError("index unavailable")):
            H.record_external_cli_changes(**args, files_diff=items[2:], chunk_index=2, total_chunks=3)
        with H.database() as db:
            self.assertGreater(db.execute("SELECT COUNT(*) FROM cli_pending_plans").fetchone()[0], 0)
        H.record_external_cli_changes(**args, files_diff=items[2:], chunk_index=2, total_chunks=3)
        with H.database() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cli_pending_plans").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0], 3)
        self.assertEqual(index.atlas_pending(repo)[1], {"0.txt", "1.txt", "2.txt"})
        generation = index.atlas_pending(repo)[0]
        self.assertEqual(H.recover_pending_cli_changes(), 0)
        self.assertEqual(index.atlas_pending(repo)[0], generation)

    def test_process_exit_chunk_recovery_on_real_server_startup(self):
        repo = self.setup_code()
        cid = self.t["id"]
        index.atlas_pending(repo)
        payload = dict(ident=cid, resource=self.r, ws=self.ws, run_id="lost", action_id="lost", engine="agy")
        script = r"""
import json, os, sys
from loop import change_history as H
def interrupt(i, n):
    if i == 1:
        os._exit(42)
items = [dict(path=f"{i:03}.txt", beforeBytes=None, afterBytes=f"version {i}\n".encode()) for i in range(121)]
H.record_external_cli_changes(**json.load(sys.stdin), files_diff=items, on_chunk_before_commit=interrupt)
"""
        writer = subprocess.run([sys.executable, "-B", "-c", script], cwd=Path(__file__).resolve().parents[1],
            input=json.dumps(payload), text=True, env=_clean_subprocess_env(HARNESS_DATA=str(self.root)), timeout=60)
        self.assertEqual(writer.returncode, 42)
        partial = R.run_summary(cid, "lost", 0)
        self.assertTrue(partial["incomplete"])
        self.assertEqual(partial["fileCount"], 100)
        for i in range(121):
            (repo / f"{i:03}.txt").write_bytes(b"now edited by someone else")
        def mismatch():
            altered = [dict(path=f"{i:03}.txt", beforeBytes=None, afterBytes=f"version {i}\n".encode()) for i in range(121)]
            for i in (0, 120):
                altered[i]["afterBytes"] = b"changed"
                with self.assertRaises(W.Problem) as err:
                    H.record_external_cli_changes(**payload, files_diff=altered)
                self.assertEqual(err.exception.args[0], "history_changed")
                self.assertFalse(H.object_path(W.digest(b"changed")).exists())
                altered[i]["afterBytes"] = f"version {i}\n".encode()
        mismatch()
        for iteration in range(2):
            ready = self.root / f"ready-{iteration}.json"
            server = _spawn_headless(self.root, ready)
            try:
                _wait_ready(ready, server, expected_pid=server.pid)
                complete = R.run_summary(cid, "lost", 0)
                self.assertFalse(complete["incomplete"], complete.get("issues"))
                self.assertEqual(complete["fileCount"], 121)
                with H.database() as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM cli_pending_plans").fetchone()[0], 0)
                    rows = db.execute("SELECT data FROM changes WHERE thread=? ORDER BY seq", (cid,)).fetchall()
                self.assertEqual(len(rows), 2)
                files = [f for row in rows for f in json.loads(row[0])["files"]]
                self.assertEqual([(f["path"], H.raw_content(f["after"])) for f in files],
                                 [(f"{i:03}.txt", f"version {i}\n".encode()) for i in range(121)])
                self.assertEqual(index.atlas_pending(repo)[1], {f"{i:03}.txt" for i in range(121)})
            finally:
                _stop_proc(server)
        mismatch()
        generation = index.atlas_pending(repo)[0]
        H.record_external_cli_changes(**payload, files_diff=[
            dict(path=f"{i:03}.txt", beforeBytes=None, afterBytes=f"version {i}\n".encode()) for i in range(121)])
        self.assertEqual(index.atlas_pending(repo)[0], generation)
