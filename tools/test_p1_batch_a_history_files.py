"""Comprehensive acceptance verification tests for Batch A (P1-06, P1-07, P1-08, P1-09)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch
import uuid

from loop import atlas_annotations as ATLAS
from loop import change_history as H
from loop import change_ranges as R
from loop import cli_engines as CE
from loop import project_shell as PS
from loop import shared_conversations as SC
from loop import turn_rewind as TR
from loop import workbench as W
from loop.engines import workspace_diff as WD
from tools import test_agent_code as A
from tools.test_conversations import ConversationFixture


_ROOT = Path(__file__).resolve().parents[1]
SIZE_4M_MINUS_1 = 4 * 1024 * 1024 - 1
SIZE_4M_EXACT = 4 * 1024 * 1024
SIZE_4M_PLUS_1 = 4 * 1024 * 1024 + 1


def _set_old_mtime(path: Path, seconds_ago: float = 7200.0) -> float:
    ts = time.time() - seconds_ago
    os.utime(path, (ts, ts))
    return ts


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _ground_truth_fs_inventory(root: Path) -> dict[str, str]:
    """Independent full-disk walk + SHA-256 inventory (never uses workspace_diff)."""
    inv: dict[str, str] = {}
    for base, dirs, names in os.walk(str(root), followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in WD._WS_SNAP_IGNORE_DIRS and not (Path(base) / d).is_symlink())
        for name in sorted(names):
            fp = Path(base) / name
            if fp.is_symlink():
                continue
            rel = fp.relative_to(root).as_posix()
            if WD._should_ignore_snapshot_rel(rel):
                continue
            inv[rel] = _sha256_file(fp)
    return inv


def _load_run_task_module(name: str = "modot_run_task_p1_batch_a_test"):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "bin" / "run-task.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _paginate_run_summary(cid: str, run_id: str) -> tuple[list[dict], list[int], dict]:
    """Collect every page of R.run_summary following nextOffset."""
    all_files: list[dict] = []
    page_sizes: list[int] = []
    last_page: dict = {}
    offset = 0
    while True:
        page = R.run_summary(cid, run_id, offset)
        last_page = page
        batch = list(page["files"])
        page_sizes.append(len(batch))
        all_files.extend(batch)
        if page["nextOffset"] is None:
            break
        offset = int(page["nextOffset"])
    return all_files, page_sizes, last_page


# ============================================================================
# P1-06: Rewind & undo linkage for imported paths, active views, and history
# ============================================================================


class P106RewindImportedAttributionTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def _bind_plain_dir_resource(self, cid: str, folder: Path, res_id: str = "res-plain") -> tuple[dict, dict]:
        ws = W.register(str(folder))
        res = {
            "id": res_id,
            "name": folder.name,
            "path": str(folder.resolve()),
            "kind": "code",
            "permission": "read",
            "write": True,
        }

        def _patch(data):
            th = data["threads"][cid]
            pid = th.get("projectId")
            if not pid:
                pid = "proj-" + uuid.uuid4().hex[:8]
                th["projectId"] = pid
                data.setdefault("projects", {})[pid] = {
                    "id": pid,
                    "name": "PlainProj",
                    "resources": {},
                }
            data["projects"][pid]["resources"][res_id] = dict(res)
            rids = list(th.get("resourceIds") or [])
            if res_id not in rids:
                rids.append(res_id)
            th["resourceIds"] = rids
            snap = dict(th.get("resourceSnapshot") or {})
            snap_res = [r for r in (snap.get("resources") or []) if r.get("id") != res_id]
            snap_res.append(dict(res))
            snap["resources"] = snap_res
            th["resourceSnapshot"] = snap
            th["workResource"] = dict(res)
            th["workspaceId"] = ws["id"]

        W.change_registry(_patch)
        return res, ws

    def _setup_two_turn_imports(
        self,
        cid: str,
        run_dir: Path,
        root_dir: Path,
        res: dict,
        ws: dict,
        *,
        turn_a_file: str = "keep_a.txt",
        turn_b_file: str = "old.txt",
        extra_b_unattributed: str | None = None,
    ) -> tuple[dict, dict, str]:
        # Turn A imports keep_a.txt
        TR.capture_turn_checkpoint(run_dir, "run-a", [root_dir], conversation_id=cid)
        before_a = WD.snapshot_workspace_files(root_dir)
        fa = root_dir / turn_a_file
        fa.write_text("".join(f"keep_a_line_{i}\n" for i in range(40)), encoding="utf-8")
        _set_old_mtime(fa, 7200.0)
        after_a = WD.snapshot_workspace_files(root_dir)
        td_a = WD.diff_workspace_snapshots(before_a, after_a, root_dir)
        row_a = H.record_external_cli_changes(
            cid, res, ws,
            run_id="run-a", action_id="act-a", engine="agy",
            files_diff=td_a["changes"],
            branch=td_a["branch"] or None, head=td_a["head"] or None,
        )

        # Turn B captures checkpoint and imports old.txt (+ optional unattributed file)
        TR.capture_turn_checkpoint(run_dir, "run-b", [root_dir], conversation_id=cid)
        before_b = WD.snapshot_workspace_files(root_dir)
        fb = root_dir / turn_b_file
        fb.write_text("".join(f"legacy_old_{i}\n" for i in range(50)), encoding="utf-8")
        _set_old_mtime(fb, 7200.0)
        old_sha = _sha256_file(fb)
        if extra_b_unattributed:
            fx = root_dir / extra_b_unattributed
            fx.write_text("".join(f"skipped_old_{i}\n" for i in range(30)), encoding="utf-8")
            _set_old_mtime(fx, 7200.0)
        after_b = WD.snapshot_workspace_files(root_dir)
        td_b = WD.diff_workspace_snapshots(before_b, after_b, root_dir)
        row_b = H.record_external_cli_changes(
            cid, res, ws,
            run_id="run-b", action_id="act-b", engine="agy",
            files_diff=td_b["changes"],
            branch=td_b["branch"] or None, head=td_b["head"] or None,
        )

        events = [
            {"seq": 1, "run_id": "run-a", "act": "user", "text": "import keep_a"},
            {"seq": 2, "run_id": "run-a", "act": "end", "status": "success"},
            {"seq": 3, "run_id": "run-b", "act": "user", "text": f"import {turn_b_file}"},
            {
                "seq": 4, "run_id": "run-b", "act": "tool",
                "action_id": "act-b-tool", "tool": "import_file", "kind": "edit",
                "args": {"path": turn_b_file}, "state": "completed", "ok": True,
                "afterSha256": old_sha,
            },
            {"seq": 5, "run_id": "run-b", "act": "end", "status": "success"},
        ]
        (run_dir / "events.jsonl").write_text(
            "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events),
            encoding="utf-8",
        )
        assert row_a is not None and row_b is not None
        return row_a, row_b, old_sha

    def test_p1_06_git_rewind_recreate_excludes_old_import_and_preserves_history(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-git"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)

        row_a, row_b, _ = self._setup_two_turn_imports(cid, run_dir, repo, self.r, self.ws)
        with H.database() as db:
            changes_count_before = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt", "old.txt"})

        code, body = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["fileRollback"]["status"], "rolled_back", body)
        self.assertFalse((repo / "old.txt").exists())
        self.assertTrue((repo / "keep_a.txt").exists())

        # Sidebar summary immediately drops rolled-back old.txt
        lds_after_rw = W.registry()["threads"][cid].get("lastDiffSummary")
        self.assertIsNotNone(lds_after_rw)
        self.assertEqual(lds_after_rw.get("importedCount"), 1)
        self.assertEqual([f["path"] for f in lds_after_rw["files"]], ["keep_a.txt"])

        # User manually creates brand-new 3-line old.txt without any CLI turn
        (repo / "old.txt").write_text("new line 1\nnew line 2\nnew line 3\n", encoding="utf-8")

        imported_after = H.imported_paths_for_conversation(cid, str(repo))
        self.assertEqual(imported_after, {"keep_a.txt"})

        wt = WD.collect_worktree_diff(repo, imported_paths=imported_after)
        self.assertEqual(wt["filesChanged"], 1, wt)
        self.assertEqual(wt["added"], 3, wt)
        self.assertEqual(wt["importedCount"], 1, wt)
        by_wt = {f["path"]: f for f in wt["files"]}
        self.assertEqual(by_wt["old.txt"]["added"], 3)
        self.assertEqual(by_wt["keep_a.txt"]["status"], "imported")

        # Workspace range view & inspect_diff (worktree / sidebar)
        ws_range = R.materialize(cid, self.r["id"], "workspace")
        ws_detail = R.detail(cid, ws_range["id"])
        ws_by_path = {f["path"]: f for f in ws_detail["files"]}
        self.assertEqual(ws_by_path["old.txt"]["status"], "added")
        self.assertEqual(ws_by_path["old.txt"]["additions"], 3)
        self.assertEqual(ws_by_path["keep_a.txt"]["status"], "imported")
        self.assertEqual(ws_detail["totals"]["additions"], 3)
        self.assertEqual(ws_detail["totals"]["imported"], 1)

        inspected = SC.inspect_diff(cid, cid)
        self.assertEqual(inspected["filesChanged"], 1)
        self.assertEqual(inspected["added"], 3)
        self.assertEqual(inspected["importedCount"], 1)

        # Active task cumulative summary excludes rolled-back Turn B old.txt, retains Turn A keep_a.txt
        task_range = R.materialize(cid, self.r["id"], "task")
        task_paths = {f["path"] for f in task_range["files"]}
        self.assertEqual(task_paths, {"keep_a.txt"})

        # Original historical records in `changes` MUST remain intact and readable
        with H.database() as db:
            changes_count_after = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        self.assertEqual(changes_count_after, changes_count_before)
        hist_b = H.detail(cid, row_b["id"])
        self.assertEqual([f["path"] for f in hist_b["files"]], ["old.txt"])
        self.assertEqual(hist_b["revision"], row_b["revision"])
        run_b_summary = R.run_summary(cid, "run-b", 0)
        self.assertEqual([f["path"] for f in run_b_summary["files"]], ["old.txt"])
        listed = H.listing(cid)
        self.assertIn(row_b["id"], {item["id"] for item in listed["changes"]})

    def test_p1_06_plain_non_git_dir_rewind_recreate_and_undo(self):
        c1, t1 = self.call("POST", body={"title": "Plain Rewind Conv"})
        self.assertEqual(c1, 200)
        cid = t1["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        plain = self.root / "plain-p1-06"
        plain.mkdir()
        res, ws = self._bind_plain_dir_resource(cid, plain, "res-plain-1")

        _, row_b, _ = self._setup_two_turn_imports(cid, run_dir, plain, res, ws)
        self.assertEqual(H.imported_paths_for_conversation(cid, str(plain)), {"keep_a.txt", "old.txt"})

        # Rewind Turn B on plain dir
        code, body = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, body)
        self.assertEqual(body["fileRollback"]["status"], "rolled_back", body)
        self.assertFalse((plain / "old.txt").exists())
        self.assertEqual(H.imported_paths_for_conversation(cid, str(plain)), {"keep_a.txt"})

        # Active task summary excludes rewound old.txt while historical run-b record stays intact
        task_range = R.materialize(cid, res["id"], "task")
        self.assertEqual({f["path"] for f in task_range["files"]}, {"keep_a.txt"})
        self.assertEqual(H.detail(cid, row_b["id"])["files"][0]["path"], "old.txt")

        # Snapshot before creating new 3-line old.txt -> counted as genuine +3
        snap_before = WD.snapshot_workspace_files(plain)
        (plain / "old.txt").write_text("p1\np2\np3\n", encoding="utf-8")
        snap_after = WD.snapshot_workspace_files(plain)
        td_new = WD.diff_workspace_snapshots(snap_before, snap_after, plain)
        self.assertEqual(td_new["filesChanged"], 1)
        self.assertEqual(td_new["added"], 3)
        self.assertEqual(td_new["importedCount"], 0)
        self.assertEqual(H.imported_paths_for_conversation(cid, str(plain)), {"keep_a.txt"})

        # Separate plain-dir undo without manual recreate restores old.txt & imported attribution ONCE
        code2, t2 = self.call("POST", body={"title": "Plain Undo Conv"})
        self.assertEqual(code2, 200)
        cid2 = t2["id"]
        run_dir2 = self.root / cid2
        run_dir2.mkdir(parents=True, exist_ok=True)
        plain2 = self.root / "plain-p1-06-undo"
        plain2.mkdir()
        res2, ws2 = self._bind_plain_dir_resource(cid2, plain2, "res-plain-2")
        self._setup_two_turn_imports(cid2, run_dir2, plain2, res2, ws2)

        c_rw, b_rw = self.call("POST", f"/{cid2}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        self.assertEqual(H.imported_paths_for_conversation(cid2, str(plain2)), {"keep_a.txt"})

        c_u, b_u = self.call("POST", f"/{cid2}/rewind/undo", {"rewindId": b_rw["rewindId"]})
        self.assertEqual(c_u, 200, b_u)
        self.assertTrue((plain2 / "old.txt").exists())
        self.assertEqual(H.imported_paths_for_conversation(cid2, str(plain2)), {"keep_a.txt", "old.txt"})
        task2 = R.materialize(cid2, res2["id"], "task")
        self.assertEqual([f["path"] for f in task2["files"]], ["keep_a.txt", "old.txt"])

    def test_p1_06_undo_restores_once_and_recreate_hits_p0_conflict_without_flipping(self):
        # Subtest 1: conflict-free undo restores Turn B's active attribution cleanly ONCE
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-undo"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        self._setup_two_turn_imports(cid, run_dir, repo, self.r, self.ws)

        c_rw, b_rw = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})

        c_u, b_u = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": b_rw["rewindId"]})
        self.assertEqual(c_u, 200, b_u)
        self.assertTrue((repo / "old.txt").exists())
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt", "old.txt"})
        task_after_undo = R.materialize(cid, self.r["id"], "task")
        self.assertEqual([f["path"] for f in task_after_undo["files"]], ["keep_a.txt", "old.txt"])
        ws_after_undo = R.detail(cid, R.materialize(cid, self.r["id"], "workspace")["id"])
        self.assertEqual(ws_after_undo["totals"], {"additions": 0, "deletions": 0, "uncounted": 0, "imported": 2})

        # Subtest 2: rewind -> manual recreate -> undo hits P0 409 conflict & NEVER flips active state
        c_rw2, b_rw2 = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw2, 200, b_rw2)
        self.assertFalse((repo / "old.txt").exists())
        (repo / "old.txt").write_text("user1\nuser2\nuser3\n", encoding="utf-8")

        c_u2, b_u2 = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": b_rw2["rewindId"]})
        self.assertEqual(c_u2, 409, b_u2)
        self.assertEqual(b_u2["code"], "rewind_undo_file_conflict")
        self.assertEqual((repo / "old.txt").read_text(encoding="utf-8"), "user1\nuser2\nuser3\n")
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})
        wt2 = WD.collect_worktree_diff(repo, imported_paths=H.imported_paths_for_conversation(cid, str(repo)))
        self.assertEqual(wt2["added"], 3)
        self.assertEqual(wt2["importedCount"], 1)

    def test_p1_06_partial_rollback_and_chat_only_rewind_preserve_on_disk_provenance(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-partial"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)

        # Turn B imports old.txt (with P0-02 tool evidence) AND skipped.txt (no tool evidence -> skipped!)
        self._setup_two_turn_imports(
            cid, run_dir, repo, self.r, self.ws,
            turn_a_file="keep_a.txt",
            turn_b_file="old.txt",
            extra_b_unattributed="skipped.txt",
        )
        self.assertEqual(
            H.imported_paths_for_conversation(cid, str(repo)),
            {"keep_a.txt", "old.txt", "skipped.txt"},
        )

        # 1) Partial rollback: old.txt removed, skipped.txt stays on disk
        c_rw, b_rw = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        self.assertEqual(b_rw["fileRollback"]["status"], "partial", b_rw)
        self.assertFalse((repo / "old.txt").exists())
        self.assertTrue((repo / "skipped.txt").exists())
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt", "skipped.txt"})

        # Recreating old.txt counts +3, while untouched skipped.txt stays imported (+0)
        (repo / "old.txt").write_text("a\nb\nc\n", encoding="utf-8")
        wt_p = WD.collect_worktree_diff(repo, imported_paths=H.imported_paths_for_conversation(cid, str(repo)))
        self.assertEqual(wt_p["filesChanged"], 1)
        self.assertEqual(wt_p["added"], 3)
        self.assertEqual(wt_p["importedCount"], 2)

        # Overwriting skipped.txt on disk invalidates its imported provenance via content-version check
        (repo / "skipped.txt").write_text("edited skipped 1\nedited skipped 2\n", encoding="utf-8")
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})

        # 2) Chat-only rewind (restoreFiles=False): on-disk imported file retains provenance until content changes
        c_new, t_new = self.call("POST", body={"title": "Chat Only Rewind"})
        self.assertEqual(c_new, 200)
        cid_chat = t_new["id"]
        run_dir_chat = self.root / cid_chat
        run_dir_chat.mkdir(parents=True, exist_ok=True)
        plain_chat = self.root / "plain-chat-only"
        plain_chat.mkdir()
        res_c, ws_c = self._bind_plain_dir_resource(cid_chat, plain_chat, "res-chat-only")
        self._setup_two_turn_imports(cid_chat, run_dir_chat, plain_chat, res_c, ws_c)

        c_co, b_co = self.call("POST", f"/{cid_chat}/rewind", {"restoreFiles": False})
        self.assertEqual(c_co, 200, b_co)
        self.assertTrue((plain_chat / "old.txt").exists())
        self.assertEqual(H.imported_paths_for_conversation(cid_chat, str(plain_chat)), {"keep_a.txt", "old.txt"})

        # Once user overwrites old.txt with 3 brand-new lines, content-hash check clears imported tag
        (plain_chat / "old.txt").write_text("fresh1\nfresh2\nfresh3\n", encoding="utf-8")
        self.assertEqual(H.imported_paths_for_conversation(cid_chat, str(plain_chat)), {"keep_a.txt"})

    def test_p1_06_restart_rebuild_from_durable_records_and_repeated_reads(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-rebuild"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        self._setup_two_turn_imports(cid, run_dir, repo, self.r, self.ws)

        c_rw, b_rw = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        (repo / "old.txt").write_text("l1\nl2\nl3\n", encoding="utf-8")

        # Wipe derived SQLite table AND prune backup dir to prove durable rebuild from rewind-history.json
        with H.database() as db:
            db.execute("DELETE FROM rewind_effects WHERE thread=?", (cid,))
            db.execute("DELETE FROM ranges WHERE thread=?", (cid,))
        shutil.rmtree(run_dir / "rewind-backups", ignore_errors=True)

        # Repeated reads rebuild derived index cleanly without resurrecting old marker or doubling totals
        for _ in range(3):
            self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})
            tr = R.materialize(cid, self.r["id"], "task")
            self.assertEqual([f["path"] for f in tr["files"]], ["keep_a.txt"])

    def test_p1_06_isolation_across_resources_conversations_and_case_sensitivity(self):
        repo1 = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-iso"])
        cid1 = self.t["id"]
        run_dir1 = self.root / cid1
        run_dir1.mkdir(parents=True, exist_ok=True)

        # Resource 2 in SAME conversation with same relative path old.txt
        dir2 = self.root / "second-resource"
        dir2.mkdir()
        res2, ws2 = self._bind_plain_dir_resource(cid1, dir2, "res-second")
        f2 = dir2 / "old.txt"
        f2.write_text("res2 old\n" * 20, encoding="utf-8")
        _set_old_mtime(f2, 7200.0)
        H.record_external_cli_changes(
            cid1, res2, ws2,
            run_id="run-res2", action_id="act-res2", engine="agy",
            files_diff=[{
                "path": "old.txt", "status": "imported", "attribution": "imported_existing_file",
                "imported": True, "beforeBytes": None, "afterBytes": f2.read_bytes(),
            }],
        )

        # Conversation 2 with same relative path old.txt (both on repo1 BEFORE cid1 recreates and on separate repo2)
        c2, t2 = self.call("POST", body={"title": "Other Conv"})
        self.assertEqual(c2, 200)
        cid2 = t2["id"]
        dir_c2 = self.root / "other-conv-repo"
        dir_c2.mkdir()
        res_c2, ws_c2 = self._bind_plain_dir_resource(cid2, dir_c2, "res-c2")
        f_c2 = dir_c2 / "old.txt"
        f_c2.write_bytes(b"c2 legacy\n")
        _set_old_mtime(f_c2, 7200.0)
        H.record_external_cli_changes(
            cid2, res_c2, ws_c2,
            run_id="run-c2", action_id="act-c2", engine="agy",
            files_diff=[{
                "path": "old.txt", "status": "imported", "attribution": "imported_existing_file",
                "imported": True, "beforeBytes": None, "afterBytes": b"c2 legacy\n",
            }],
        )
        H.record_external_cli_changes(
            cid2, self.r, self.ws,
            run_id="run-c2-shared", action_id="act-c2-shared", engine="agy",
            files_diff=[{
                "path": "old.txt", "status": "imported", "attribution": "imported_existing_file",
                "imported": True, "beforeBytes": None, "afterBytes": b"c2 shared legacy\n",
            }],
        )

        # Rewind ONLY repo1 in cid1 (using uppercase OLD.txt to verify Windows case-insensitivity)
        self._setup_two_turn_imports(cid1, run_dir1, repo1, self.r, self.ws, turn_b_file="OLD.txt")
        c_rw, b_rw = self.call("POST", f"/{cid1}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        # Immediately after cid1 rewinds repo1/OLD.txt (file absent), cid2's rewind state on repo1 is NOT affected by cid1's rewind
        self.assertEqual(H.imported_paths_for_conversation(cid2, str(repo1)), {"old.txt"})

        (repo1 / "old.txt").write_text("lower1\nlower2\nlower3\n", encoding="utf-8")

        # Windows case-insensitive: OLD.txt rewound clears lowercase old.txt in cid1/repo1
        self.assertEqual(H.imported_paths_for_conversation(cid1, str(repo1)), {"keep_a.txt"})
        # Resource 2 in cid1 and Conv 2's separate checkout are completely isolated and unaffected
        self.assertEqual(H.imported_paths_for_conversation(cid1, str(dir2)), {"old.txt"})
        self.assertEqual(H.imported_paths_for_conversation(cid2, str(dir_c2)), {"old.txt"})

        # Case-sensitive volume semantics (e.g. macOS case-sensitive APFS / Linux): OLD.txt and old.txt stay distinct
        with patch.object(H, "_path_is_case_insensitive", return_value=False):
            c3, t3 = self.call("POST", body={"title": "Case Sensitive Sim"})
            self.assertEqual(c3, 200)
            cid3 = t3["id"]
            d_cs = self.root / "cs-dir"
            d_cs.mkdir()
            res_cs, ws_cs = self._bind_plain_dir_resource(cid3, d_cs, "res-cs")
            H.record_external_cli_changes(
                cid3, res_cs, ws_cs,
                run_id="run-cs-a", action_id="act-cs-a", engine="agy",
                files_diff=[{
                    "path": "OLD.txt", "status": "imported", "attribution": "imported_existing_file",
                    "imported": True, "beforeBytes": None, "afterBytes": b"upper\n",
                }],
            )
            H.record_external_cli_changes(
                cid3, res_cs, ws_cs,
                run_id="run-cs-b", action_id="act-cs-b", engine="agy",
                files_diff=[{
                    "path": "old.txt", "status": "imported", "attribution": "imported_existing_file",
                    "imported": True, "beforeBytes": None, "afterBytes": b"lower\n",
                }],
            )
            H.record_rewind_effect(
                cid3, "rwcs0001", "run-cs-b",
                restore_files=True,
                file_rollback_status="rolled_back",
                applied_file_changes=[{
                    "root": str(d_cs.resolve()),
                    "entries": [{"rel": "old.txt", "action": "removed"}],
                }],
            )
            self.assertEqual(H.imported_paths_for_conversation(cid3, str(d_cs)), {"OLD.txt"})

    def test_p1_06_dotfile_rewind_recreate_and_task_range_preserves_leading_dot(self):
        """Regression test: dotfiles like .env and .gitignore must not lose their leading dot during rewind linkage."""
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-06-dotfile"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)

        # Confirm _should_ignore_snapshot_rel keeps leading dots (does not turn .agents/.venv/.git into agents/venv/git)
        self.assertTrue(WD._should_ignore_snapshot_rel(".agents/mcp_config.json"))
        self.assertTrue(WD._should_ignore_snapshot_rel("./.venv/bin/python"))
        self.assertFalse(WD._should_ignore_snapshot_rel(".env"))
        self.assertFalse(WD._should_ignore_snapshot_rel("./.gitignore"))

        # Turn A imports keep_a.txt; Turn B imports .custom-dotfile (and .gitignore)
        self._setup_two_turn_imports(
            cid, run_dir, repo, self.r, self.ws,
            turn_a_file="keep_a.txt",
            turn_b_file=".env",
        )
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt", ".env"})

        # Rewind Turn B -> removes .env
        c_rw, b_rw = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(c_rw, 200, b_rw)
        self.assertEqual(b_rw["fileRollback"]["status"], "rolled_back", b_rw)
        self.assertFalse((repo / ".env").exists())

        # Both imported_paths_for_conversation and active task range MUST exclude rewound .env
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})
        task_range = R.materialize(cid, self.r["id"], "task")
        self.assertEqual({f["path"] for f in task_range["files"]}, {"keep_a.txt"})

        # Wipe derived table to verify durable rebuild ALSO preserves leading dot
        with H.database() as db:
            db.execute("DELETE FROM rewind_effects WHERE thread=?", (cid,))
        self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), {"keep_a.txt"})

        # Recreate .env with 3 brand-new lines -> counted as genuine +3 (not stuck in imported)
        (repo / ".env").write_text("A=1\nB=2\nC=3\n", encoding="utf-8")
        wt = WD.collect_worktree_diff(repo, imported_paths=H.imported_paths_for_conversation(cid, str(repo)))
        self.assertEqual(wt["filesChanged"], 1)
        self.assertEqual(wt["added"], 3)
        self.assertEqual(wt["importedCount"], 1)


# ============================================================================
# P1-07: Plain directory scan (>4,000 files), unverified/incomplete, telemetry
# ============================================================================


class P107PlainDirScanCoverageTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def test_p1_07_boundaries_3999_4000_4001_multidir_and_telemetry(self):
        # 3,999, 4,000, and 4,001 flat boundary counts + multi-dir
        for count in (3999, 4000, 4001):
            with self.subTest(file_count=count):
                ws = self.root / f"plain-{count}"
                ws.mkdir()
                for i in range(count):
                    (ws / f"{i:04d}.txt").write_text(f"v{i:04d}\n", encoding="utf-8")

                tracemalloc.start()
                t0 = time.perf_counter()
                before = WD.snapshot_workspace_files(ws)
                last_name = f"{count - 1:04d}.txt"
                # Equal-length modification on the last file!
                (ws / last_name).write_text(f"M{count - 1:04d}\n", encoding="utf-8")
                after = WD.snapshot_workspace_files(ws)
                diff_mod = WD.diff_workspace_snapshots(before, after, ws)
                elapsed = time.perf_counter() - t0
                _cur_mem, peak_mem = tracemalloc.get_traced_memory()
                tracemalloc.stop()

                self.assertEqual(before["mode"], "fs")
                self.assertEqual(len(before["files"]), count)
                self.assertFalse(diff_mod["incomplete"])
                self.assertEqual(diff_mod["filesChanged"], 1)
                self.assertEqual(diff_mod["changes"][0]["path"], last_name)
                self.assertEqual(diff_mod["changes"][0]["status"], "modified")

                if count == 4001:
                    print(
                        f"[P1-07 TELEMETRY 4001] elapsed={elapsed:.3f}s "
                        f"bytesRead={diff_mod['scanStats']['bytesRead']} "
                        f"cachedBytes={diff_mod['scanStats']['beforeContentCachedBytes']} "
                        f"peakMemMiB={peak_mem / (1024 * 1024):.2f}",
                        flush=True,
                    )
                    # Insert -first.txt -> ONLY 1 addition, ZERO false deletes
                    before_ins = after
                    (ws / "-first.txt").write_text("first!\n", encoding="utf-8")
                    after_ins = WD.snapshot_workspace_files(ws)
                    diff_ins = WD.diff_workspace_snapshots(before_ins, after_ins, ws)
                    self.assertEqual([(c["path"], c["status"]) for c in diff_ins["changes"]], [("-first.txt", "added")])
                    # Confirm against independent ground-truth inventory
                    gt = _ground_truth_fs_inventory(ws)
                    self.assertEqual(len(gt), 4002)
                    self.assertIn("3999.txt", gt)
                    self.assertIn("4000.txt", gt)

                    # Real delete -> confirmed deleted
                    (ws / "2500.txt").unlink()
                    after_del = WD.snapshot_workspace_files(ws)
                    diff_del = WD.diff_workspace_snapshots(after_ins, after_del, ws)
                    self.assertEqual([(c["path"], c["status"]) for c in diff_del["changes"]], [("2500.txt", "deleted")])

                    # Only reuse the old body after verifying its digest, even for old mtimes
                    old_ts = time.time() - 120.0
                    for i in range(100):
                        os.utime(ws / f"{i:04d}.txt", (old_ts, old_ts))
                    b_ref = WD.snapshot_workspace_files(ws)
                    a_ref = WD.snapshot_workspace_files(ws, reference=b_ref)
                    self.assertEqual(a_ref["scanStats"]["bytesRead"], b_ref["scanStats"]["bytesRead"])
                    self.assertIs(a_ref["files"]["0001.txt"]["bytes"], b_ref["files"]["0001.txt"]["bytes"])
                    self.assertFalse(WD.diff_workspace_snapshots(b_ref, a_ref, ws)["changes"])

        # Multi-directory 4,001-file tree
        md_ws = self.root / "plain-multidir"
        md_ws.mkdir()
        for i in range(4001):
            sub = md_ws / f"dir_{i // 250:02d}" / f"sub_{(i // 50) % 5}"
            sub.mkdir(parents=True, exist_ok=True)
            (sub / f"f_{i:04d}.txt").write_text(f"m-{i}\n", encoding="utf-8")
        b_md = WD.snapshot_workspace_files(md_ws)
        self.assertEqual(len(b_md["files"]), 4001)
        deep_target = md_ws / "dir_16" / "sub_0" / "f_4000.txt"
        deep_target.write_text("m-4000-edited\n", encoding="utf-8")
        (md_ws / "dir_00" / "sub_0" / "-aaa.txt").write_text("new\n", encoding="utf-8")
        (md_ws / "dir_08" / "sub_0" / "f_2000.txt").unlink()
        a_md = WD.snapshot_workspace_files(md_ws)
        d_md = WD.diff_workspace_snapshots(b_md, a_md, md_ws)
        self.assertEqual(
            {(c["path"], c["status"]) for c in d_md["changes"]},
            {
                ("dir_00/sub_0/-aaa.txt", "added"),
                ("dir_08/sub_0/f_2000.txt", "deleted"),
                ("dir_16/sub_0/f_4000.txt", "modified"),
            },
        )

    def test_p1_07_content_budget_caps_ram_and_still_detects_edit_beyond_budget(self):
        ws = self.root / "plain-budget"
        ws.mkdir()
        payload = "x" * 99 + "\n"  # 100 bytes x 4,001 = ~400 KB
        for i in range(4001):
            (ws / f"{i:04d}.txt").write_text(payload, encoding="utf-8")

        # Cap in-memory body cache at 32 KiB (far below 400 KB)
        with patch.object(WD, "_WS_SNAP_CONTENT_BUDGET_BYTES", 32 * 1024):
            before = WD.snapshot_workspace_files(ws)
            self.assertLessEqual(before["scanStats"]["contentCachedBytes"], 32 * 1024)
            self.assertEqual(len(before["files"]), 4001)
            self.assertIsNone(before["files"]["4000.txt"]["bytes"])
            self.assertIsNotNone(before["files"]["4000.txt"]["hash"])

            (ws / "4000.txt").write_bytes(b"y" * 99 + b"\n")
            after = WD.snapshot_workspace_files(ws)
            diff = WD.diff_workspace_snapshots(before, after, ws)
            self.assertEqual(diff["filesChanged"], 1)
            self.assertEqual(diff["changes"][0]["path"], "4000.txt")
            self.assertEqual(diff["changes"][0]["status"], "modified")
            self.assertEqual(diff["changes"][0]["afterBytes"], b"y" * 99 + b"\n")

    def test_p1_07_read_failure_truncation_midscan_move_ignored_and_recovery(self):
        repo = self.setup_code()
        cid = self.t["id"]
        ws = self.root / "plain-faults"
        ws.mkdir()
        for i in range(30):
            (ws / f"{i:02d}.txt").write_text(f"line-{i}\n", encoding="utf-8")
        # Ignored directories & session record must remain excluded
        (ws / "node_modules").mkdir()
        (ws / "node_modules" / "pkg.js").write_text("ignored\n", encoding="utf-8")
        (ws / "__pycache__").mkdir()
        (ws / "__pycache__" / "x.pyc").write_bytes(b"\x00\x01")
        (ws / "会话记录.md").write_text("record\n", encoding="utf-8")

        before = WD.snapshot_workspace_files(ws)
        self.assertEqual(len(before["files"]), 30)

        # 1) Single-file read failure during after scan: NEVER marked deleted or "无改动", propagated to history/ranges & blocked from P0 rewind evidence
        orig_inspect = WD._inspect_file_content

        def _fail_one(path: Path, *, retain_bytes: bool = True):
            if path.name == "15.txt":
                return None, time.time(), time.time_ns(), None, 8, "read_failed:PermissionError", 0
            return orig_inspect(path, retain_bytes=retain_bytes)

        with patch.object(WD, "_inspect_file_content", side_effect=_fail_one):
            after_err = WD.snapshot_workspace_files(ws)
            diff_err = WD.diff_workspace_snapshots(before, after_err, ws)

        self.assertTrue(diff_err["incomplete"])
        self.assertIn("15.txt", diff_err["unverifiedPaths"])
        self.assertNotIn("15.txt", [c["path"] for c in diff_err["changes"]])
        self.assertNotEqual(diff_err["summary"], "无改动")
        self.assertTrue(any(i["code"] == "file_read_failed" and i["path"] == "15.txt" for i in diff_err["scanIssues"]))

        # Persist incomplete scan into change_history -> ranges & turn_attribution_summary reflect incompleteness
        c_f, t_f = self.call("POST", body={"title": "Fault Scan Conv"})
        self.assertEqual(c_f, 200)
        cid_f = t_f["id"]
        ws_plain_obj = W.register(str(ws))
        res_plain = {"id": "res-fault", "name": ws.name, "path": str(ws.resolve()), "kind": "code", "permission": "read", "write": True}

        def _attach_res(data):
            th = data["threads"][cid_f]
            pid = th.get("projectId") or "proj-fault"
            th["projectId"] = pid
            data.setdefault("projects", {}).setdefault(pid, {"id": pid, "name": "FaultProj", "resources": {}})
            data["projects"][pid]["resources"]["res-fault"] = dict(res_plain)
            th["resourceIds"] = list(th.get("resourceIds") or []) + ["res-fault"]
            snap = dict(th.get("resourceSnapshot") or {})
            snap["resources"] = list(snap.get("resources") or []) + [dict(res_plain)]
            th["resourceSnapshot"] = snap

        W.change_registry(_attach_res)
        row_inc = H.record_external_cli_changes(
            cid_f, res_plain, ws_plain_obj,
            run_id="run-inc-07", action_id="act-inc-07", engine="agy",
            files_diff=diff_err["changes"],
            scan_incomplete=diff_err["incomplete"],
            scan_issues=diff_err["scanIssues"],
            unverified_paths=diff_err["unverifiedPaths"],
        )
        self.assertIsNotNone(row_inc)
        self.assertTrue(row_inc["scanIncomplete"])
        mat_inc = R.materialize(cid_f, "res-fault", "run", "run-inc-07")
        self.assertTrue(mat_inc["incomplete"])
        self.assertTrue(any(i["code"] == "file_read_failed" and i["path"] == "15.txt" for i in mat_inc["issues"]))
        rs_inc = R.run_summary(cid_f, "run-inc-07", 0)
        self.assertTrue(rs_inc["incomplete"])
        attr_inc = H.turn_attribution_summary(cid_f, "run-inc-07", str(ws))
        self.assertTrue(attr_inc["hasUnknownOwnRecord"])
        self.assertEqual(attr_inc["verifiedPaths"], {})
        self.assertEqual(attr_inc["observedPaths"], {})

        # 2) Fault clears -> rescan recovers cleanly
        after_ok = WD.snapshot_workspace_files(ws)
        diff_ok = WD.diff_workspace_snapshots(before, after_ok, ws)
        self.assertFalse(diff_ok["incomplete"])
        self.assertEqual(diff_ok["unverifiedPaths"], [])
        self.assertEqual(diff_ok["filesChanged"], 0)
        self.assertEqual(diff_ok["summary"], "无改动")

        # 3) Truncated path ceiling NEVER reports pushed-out files as confirmed deleted
        with patch.object(WD, "_WS_SNAP_MAX_PATHS", 20):
            b_trunc = WD.snapshot_workspace_files(ws)
            (ws / "-first.txt").write_text("inserted\n", encoding="utf-8")
            a_trunc = WD.snapshot_workspace_files(ws)
            d_trunc = WD.diff_workspace_snapshots(b_trunc, a_trunc, ws)
        self.assertTrue(b_trunc["truncated"])
        self.assertTrue(a_trunc["truncated"])
        self.assertTrue(d_trunc["incomplete"])
        self.assertEqual([c for c in d_trunc["changes"] if c["status"] == "deleted"], [])
        self.assertTrue(any(i["code"] == "uncovered_after_snapshot" for i in d_trunc["scanIssues"]))
        (ws / "-first.txt").unlink()

        # 4) Mid-scan file move/disappearance handled without crash
        def _vanish_one(path: Path, *, retain_bytes: bool = True):
            if path.name == "10.txt":
                return None, None, None, None, 0, None, 0
            return orig_inspect(path, retain_bytes=retain_bytes)

        with patch.object(WD, "_inspect_file_content", side_effect=_vanish_one):
            snap_moved = WD.snapshot_workspace_files(ws)
        self.assertNotIn("10.txt", snap_moved["files"])
        self.assertEqual(len(snap_moved["files"]), 29)

        # 5) Git mode remains intact (dirty, untracked, ignored)
        (repo / ".gitignore").write_text("ignored_dir/\n*.ign\n", encoding="utf-8")
        (repo / "ignored_dir").mkdir()
        (repo / "ignored_dir" / "a.txt").write_text("ign\n", encoding="utf-8")
        (repo / "skip.ign").write_text("ign\n", encoding="utf-8")
        b_git = WD.snapshot_workspace_files(repo)
        self.assertEqual(b_git["mode"], "git")
        (repo / "calc.py").write_text("# dirty edit\n", encoding="utf-8")
        (repo / "untracked_new.py").write_text("u = 1\n", encoding="utf-8")
        a_git = WD.snapshot_workspace_files(repo)
        d_git = WD.diff_workspace_snapshots(b_git, a_git, repo)
        self.assertEqual(
            {(c["path"], c["status"]) for c in d_git["changes"]},
            {("calc.py", "modified"), ("untracked_new.py", "added")},
        )

        # 6) Symlink files stay distinct from regular text/binary files without fabricating line counts
        ws_sym = self.root / "plain-sym"
        ws_sym.mkdir()
        (ws_sym / "real.txt").write_text("hello\n", encoding="utf-8")
        sym_link = ws_sym / "link.txt"
        created_real_symlink = False
        try:
            os.symlink(ws_sym / "real.txt", sym_link)
            created_real_symlink = True
        except OSError:
            created_real_symlink = False
        if created_real_symlink:
            s_snap = WD.snapshot_workspace_files(ws_sym)
            self.assertEqual(s_snap["files"]["link.txt"]["kind"], "symlink")
            self.assertEqual(s_snap["files"]["real.txt"]["kind"], "file")
        else:
            # Verify symlink classification path deterministically when Windows lacks SeCreateSymbolicLinkPrivilege
            fake_link = ws_sym / "real.txt"
            with patch.object(Path, "is_symlink", return_value=True), \
                 patch.object(os, "readlink", return_value="target.txt"):
                raw_s, _mt, _mns, dg_s, _sz, err_s, _br = WD._inspect_file_content(fake_link)
            self.assertIsNone(err_s)
            self.assertIsNone(dg_s)
            self.assertEqual(raw_s["kind"], "symlink")
            self.assertEqual(raw_s["linkTarget"], "target.txt")

    def test_p1_07_plus_p1_08_combined_4001_files_plus_121_new_persisted(self):
        c_cmb, t_cmb = self.call("POST", body={"title": "Combo 07+08"})
        self.assertEqual(c_cmb, 200)
        cid = t_cmb["id"]
        ws = self.root / "plain-07-08-combo"
        ws.mkdir()
        for i in range(4001):
            (ws / f"base_{i:04d}.txt").write_text(f"b{i}\n", encoding="utf-8")

        ws_obj = W.register(str(ws))
        res = {"id": "res-combo", "name": ws.name, "path": str(ws.resolve()), "kind": "code", "permission": "read", "write": True}

        def _attach(data):
            th = data["threads"][cid]
            pid = th.get("projectId") or "proj-combo"
            th["projectId"] = pid
            data.setdefault("projects", {}).setdefault(pid, {"id": pid, "name": "Combo", "resources": {}})
            data["projects"][pid]["resources"]["res-combo"] = dict(res)
            th["resourceIds"] = list(th.get("resourceIds") or []) + ["res-combo"]
            snap = dict(th.get("resourceSnapshot") or {})
            snap["resources"] = list(snap.get("resources") or []) + [dict(res)]
            th["resourceSnapshot"] = snap

        W.change_registry(_attach)

        before = WD.snapshot_workspace_files(ws)
        new_paths = []
        written = []
        for idx in range(121):
            rel = f"zz_added_{idx:03d}.py"
            fp = ws / rel
            fp.write_text(f"x = {idx}\n", encoding="utf-8")
            new_paths.append(rel)
            written.append(str(fp))
        after = WD.snapshot_workspace_files(ws)
        td = WD.diff_workspace_snapshots(before, after, ws, written_paths=written)

        self.assertFalse(td["incomplete"])
        self.assertEqual(td["filesChanged"], 121)
        self.assertEqual(len(td["files"]), 80)
        self.assertEqual(len(td["changes"]), 121)

        H.record_external_cli_changes(
            cid, res, ws_obj,
            run_id="run-combo-0708", action_id="act-combo-0708", engine="agy",
            files_diff=td["changes"],
        )
        all_rows, page_sizes, last_page = _paginate_run_summary(cid, "run-combo-0708")
        self.assertEqual(page_sizes, [100, 21])
        self.assertFalse(last_page["incomplete"])
        self.assertEqual(sorted(f["path"] for f in all_rows), sorted(new_paths))


# ============================================================================
# P1-08: Separate preview (80) from full persistence (no 120 cap) + chunks
# ============================================================================


class P108CompletePersistenceAndPaginationTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def test_p1_08_boundary_counts_79_80_81_119_120_121_201_with_mod_del_and_details(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-08-bounds"])
        cid = self.t["id"]

        # Seed 2 committed files to test genuine modify & delete inside 121/201 batches
        (repo / "mod_target.py").write_text("old_mod = 1\n", encoding="utf-8")
        (repo / "del_target.py").write_text("to_delete = 1\n", encoding="utf-8")
        W.safe_git(self.ws, ["add", "mod_target.py", "del_target.py"])
        W.safe_git(self.ws, ["commit", "-m", "seed mod and del"])

        for n in (79, 80, 81, 119, 120, 121, 201):
            with self.subTest(genuine_count=n):
                sub_dir = f"b_{n:03d}"
                (repo / sub_dir).mkdir(exist_ok=True)
                before = WD.snapshot_workspace_files(repo)

                expected: list[str] = []
                written: list[str] = []
                add_count = n
                if n in (121, 201):
                    # Include 1 modify + 1 delete + (n-2) adds
                    (repo / "mod_target.py").write_text(f"new_mod = {n}\nextra = True\n", encoding="utf-8")
                    expected.append("mod_target.py")
                    written.append(str(repo / "mod_target.py"))
                    if (repo / "del_target.py").exists():
                        (repo / "del_target.py").unlink()
                        expected.append("del_target.py")
                        add_count = n - 2
                    else:
                        add_count = n - 1

                for idx in range(add_count):
                    rel = f"{sub_dir}/f_{idx:03d}.py"
                    fp = repo / rel
                    fp.write_text(f"val = {idx}\n", encoding="utf-8")
                    expected.append(rel)
                    written.append(str(fp))

                after = WD.snapshot_workspace_files(repo)
                td = WD.diff_workspace_snapshots(before, after, repo, max_patch_chars=400000, written_paths=written)

                self.assertEqual(td["filesChanged"], n)
                self.assertEqual(td["changedCount"], n)
                self.assertEqual(len(td["files"]), min(n, 80))
                self.assertEqual(len(td["changes"]), n)

                run_id = f"run-bound-{n}"
                H.record_external_cli_changes(
                    cid, self.r, self.ws,
                    run_id=run_id, action_id=f"act-bound-{n}", engine="agy",
                    files_diff=td["changes"], branch=td["branch"], head=td["head"],
                )
                all_rows, page_sizes, last_page = _paginate_run_summary(cid, run_id)
                self.assertEqual(last_page["fileCount"], n)
                self.assertFalse(last_page["incomplete"])
                self.assertEqual(sorted(f["path"] for f in all_rows), sorted(expected))
                self.assertEqual(len(all_rows), len({f["path"] for f in all_rows}))
                if n == 121:
                    self.assertEqual(page_sizes, [100, 21])
                elif n == 201:
                    self.assertEqual(page_sizes, [100, 100, 1])

                # Open detail on last file, modified file, and deleted file
                by_p = {f["path"]: f for f in all_rows}
                last_item = all_rows[-1]
                p_after = R.file_page(cid, last_item["changeId"], last_item["fileIndex"], last_item["revision"], "after")
                self.assertTrue(p_after["complete"])
                if "mod_target.py" in by_p:
                    m_it = by_p["mod_target.py"]
                    self.assertEqual(m_it["status"], "modified")
                    m_diff = R.file_page(cid, m_it["changeId"], m_it["fileIndex"], m_it["revision"], "diff")
                    self.assertIn(f"+new_mod = {n}", m_diff["text"])
                if "del_target.py" in by_p:
                    d_it = by_p["del_target.py"]
                    self.assertEqual(d_it["status"], "deleted")
                    d_before = R.file_page(cid, d_it["changeId"], d_it["fileIndex"], d_it["revision"], "before")
                    self.assertIn("to_delete = 1", d_before["text"])
                    # Restore del_target.py for 201 run
                    (repo / "del_target.py").write_text("to_delete = 1\n", encoding="utf-8")

    def test_p1_08_121_genuine_plus_135_imported_and_truncated_patch(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-08-mix"])
        cid = self.t["id"]

        before = WD.snapshot_workspace_files(repo)
        imported_paths = []
        for idx in range(135):
            rel = f"a_imp_{idx:03d}.py"
            fp = repo / rel
            fp.write_text("old = 1\n" * 30, encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
            imported_paths.append(rel)

        genuine_paths = []
        written = []
        for idx in range(121):
            rel = f"z_gen_{idx:03d}.py"
            fp = repo / rel
            fp.write_text(f"gen = {idx}\n", encoding="utf-8")
            genuine_paths.append(rel)
            written.append(str(fp))

        after = WD.snapshot_workspace_files(repo)
        # Deliberately tiny max_patch_chars so patch text IS truncated, while paths MUST remain complete
        td = WD.diff_workspace_snapshots(before, after, repo, max_patch_chars=200, written_paths=written)

        self.assertTrue(td["patchTruncated"])
        self.assertLessEqual(len(td["patch"]), 200)
        self.assertEqual(td["filesChanged"], 121)
        self.assertEqual(td["importedCount"], 135)
        self.assertEqual(td["added"], 121)
        self.assertEqual(len(td["files"]), 80)
        self.assertEqual(len(td["changes"]), 256)
        # Genuine changes ordered strictly BEFORE imported
        self.assertTrue(all(c["status"] == "added" for c in td["changes"][:121]))
        self.assertTrue(all(c["status"] == "imported" for c in td["changes"][121:]))

        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-mix-256", action_id="act-mix-256", engine="agy",
            files_diff=td["changes"], branch=td["branch"], head=td["head"],
        )
        all_rows, page_sizes, last_page = _paginate_run_summary(cid, "run-mix-256")
        self.assertEqual(page_sizes, [100, 100, 56])
        self.assertEqual(last_page["fileCount"], 256)
        self.assertEqual(last_page["totals"], {"additions": 121, "deletions": 0, "uncounted": 0, "imported": 135})
        self.assertEqual([f["path"] for f in all_rows[:121]], sorted(genuine_paths))
        self.assertEqual([f["path"] for f in all_rows[121:]], sorted(imported_paths))

    def test_p1_08_chunk_failure_missing_range_replay_and_restart_resume(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-08-chunk"])
        cid = self.t["id"]

        before = WD.snapshot_workspace_files(repo)
        expected = []
        written = []
        for idx in range(201):
            rel = f"c_{idx:03d}.py"
            fp = repo / rel
            fp.write_text(f"chunk_v = {idx}\n", encoding="utf-8")
            expected.append(rel)
            written.append(str(fp))
        after = WD.snapshot_workspace_files(repo)
        td = WD.diff_workspace_snapshots(before, after, repo, written_paths=written)
        self.assertEqual(len(td["changes"]), 201)

        # Simulate mid-batch failure on chunk 1 (of 3 chunks: 0, 1, 2)
        def _fail_chunk_1(c_idx: int, total_c: int):
            if c_idx == 1:
                raise RuntimeError("simulated_mid_chunk_disk_error")

        with self.assertRaisesRegex(RuntimeError, "simulated_mid_chunk_disk_error"):
            H.record_external_cli_changes(
                cid, self.r, self.ws,
                run_id="run-chunk-201", action_id="act-chunk-201", engine="agy",
                files_diff=td["changes"], chunk_size=100,
                on_chunk_before_commit=_fail_chunk_1,
            )

        batches_failed = H.cli_change_batch_status(cid, self.r["id"], "run-chunk-201", "act-chunk-201")
        self.assertEqual(len(batches_failed), 1)
        self.assertEqual(batches_failed[0]["status"], "failed")
        self.assertEqual(batches_failed[0]["completedChunks"], [0])
        self.assertEqual(batches_failed[0]["missingChunks"], [1, 2])

        # Materialized range and run_summary MUST report incomplete + missing range (NOT full success!)
        mat_inc = R.materialize(cid, self.r["id"], "run", "run-chunk-201")
        self.assertTrue(mat_inc["incomplete"])
        self.assertTrue(
            any(i["code"] == "change_batch_incomplete" and "1,2" in str(i.get("path") or "") for i in mat_inc["issues"]),
            mat_inc["issues"],
        )
        rs_inc = R.run_summary(cid, "run-chunk-201", 0)
        self.assertTrue(rs_inc["incomplete"])
        self.assertEqual(rs_inc["fileCount"], 100)

        # Replay already-committed chunk 0 -> idempotent, zero duplicate rows
        with H.database() as db:
            rows_before_replay = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-chunk-201", action_id="act-chunk-201", engine="agy",
            files_diff=td["changes"][:100], chunk_index=0, total_chunks=3,
        )
        with H.database() as db:
            rows_after_replay = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        self.assertEqual(rows_after_replay, rows_before_replay)

        # Resume after restart with the full changes list & same (run_id, action_id) -> completes chunks 1 & 2
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-chunk-201", action_id="act-chunk-201", engine="agy",
            files_diff=td["changes"], chunk_size=100,
        )
        batches_ok = H.cli_change_batch_status(cid, self.r["id"], "run-chunk-201", "act-chunk-201")
        self.assertEqual(batches_ok[0]["status"], "complete")
        self.assertEqual(batches_ok[0]["completedChunks"], [0, 1, 2])
        self.assertEqual(batches_ok[0]["missingChunks"], [])

        # Replaying a middle chunk (chunk 1) after full completion keeps totals & row count unchanged
        with H.database() as db:
            rows_complete = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-chunk-201", action_id="act-chunk-201", engine="agy",
            files_diff=td["changes"][100:200], chunk_index=1, total_chunks=3,
        )
        with H.database() as db:
            rows_after_mid_replay = db.execute("SELECT COUNT(*) FROM changes WHERE thread=?", (cid,)).fetchone()[0]
        self.assertEqual(rows_after_mid_replay, rows_complete)

        all_rows, page_sizes, last_page = _paginate_run_summary(cid, "run-chunk-201")
        self.assertEqual(page_sizes, [100, 100, 1])
        self.assertFalse(last_page["incomplete"])
        self.assertEqual(last_page["totals"], {"additions": 201, "deletions": 0, "uncounted": 0})
        self.assertEqual(sorted(f["path"] for f in all_rows), sorted(expected))

        # Also test chunk-0 failure (0 rows committed to changes/run_baselines): run_summary MUST report incomplete=True!
        def _fail_chunk_0(c_idx: int, total_c: int):
            if c_idx == 0:
                raise RuntimeError("simulated_chunk_0_failure")

        with self.assertRaisesRegex(RuntimeError, "simulated_chunk_0_failure"):
            H.record_external_cli_changes(
                cid, self.r, self.ws,
                run_id="run-chunk0-fail", action_id="act-chunk0-fail", engine="agy",
                files_diff=td["changes"][:121], chunk_size=100,
                on_chunk_before_commit=_fail_chunk_0,
            )
        b0 = H.cli_change_batch_status(cid, self.r["id"], "run-chunk0-fail", "act-chunk0-fail")
        self.assertEqual(b0[0]["status"], "failed")
        self.assertEqual(b0[0]["completedChunks"], [])
        self.assertEqual(b0[0]["missingChunks"], [0, 1])

        rs0 = R.run_summary(cid, "run-chunk0-fail", 0)
        self.assertTrue(rs0["incomplete"], rs0)
        self.assertEqual(rs0["fileCount"], 0)
        mat0 = R.materialize(cid, self.r["id"], "run", "run-chunk0-fail")
        self.assertTrue(mat0["incomplete"])
        self.assertTrue(
            any(i["code"] == "change_batch_incomplete" and "0,1" in str(i.get("path") or "") for i in mat0["issues"]),
            mat0["issues"],
        )

        # Resuming after chunk-0 failure converges to complete=True (incomplete=False) with all 121 paths
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-chunk0-fail", action_id="act-chunk0-fail", engine="agy",
            files_diff=td["changes"][:121], chunk_size=100,
        )
        rows0_ok, sizes0_ok, last0_ok = _paginate_run_summary(cid, "run-chunk0-fail")
        self.assertEqual(sizes0_ok, [100, 21])
        self.assertFalse(last0_ok["incomplete"])
        self.assertEqual(len(rows0_ok), 121)

    def test_p1_08_run_task_full_persistence_atlas_handoff_and_p0_attribution(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-08-e2e"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        task_file = run_dir / "task.md"
        task_file.write_text("generate 121 python modules", encoding="utf-8")
        out_file = run_dir / "out.md"

        rt_mod = _load_run_task_module()
        expected_paths = [f"m_{i:03d}.py" for i in range(121)]
        atlas_captured: dict[str, list[str]] = {}

        def fake_cli_turn(**kwargs):
            cwd = Path(kwargs["cwd"])
            before = WD.snapshot_workspace_files(cwd)
            written = []
            for rel in expected_paths:
                fp = cwd / rel
                fp.write_text(f"MOD = '{rel}'\n", encoding="utf-8")
                written.append(str(fp))
            after = WD.snapshot_workspace_files(cwd)
            td = WD.diff_workspace_snapshots(before, after, cwd, written_paths=written)
            gd = WD.collect_worktree_diff(cwd, written_paths=written)
            return {
                "ok": True,
                "text": "created 121 modules",
                "turnChanges": td["changes"],
                "diff": gd,
                "usage": {},
                "metrics": {},
            }

        def capture_atlas(*args, **kwargs):
            atlas_captured["changed_paths"] = list(kwargs.get("changed_paths") or [])
            return {"ok": True, "auto": True}

        args = rt_mod._parse_cli_args([
            "--task", str(task_file),
            "--out", str(out_file),
            "--session", str(run_dir),
            "--cwd", str(repo),
        ])
        self.assertIsNotNone(args)
        created_leases = []
        orig_lease = rt_mod.Lease

        def _cap_lease(*la, **lkw):
            obj = orig_lease(*la, **lkw)
            created_leases.append(obj)
            return obj

        try:
            with patch.object(rt_mod, "Lease", side_effect=_cap_lease), \
                 patch.object(rt_mod.atexit, "register", side_effect=lambda fn, *a, **kw: fn), \
                 patch.object(CE, "run_cli_turn", side_effect=fake_cli_turn), \
                 patch.object(ATLAS, "auto_record_git_turn_if_needed", side_effect=capture_atlas):
                rc = rt_mod._execute_external_cli_engine(
                    args,
                    {"kind": "cli", "engine": "agy", "model": "test"},
                    task_p=task_file,
                    trace=None,
                    resume_p=None,
                    session_p=run_dir,
                    task="generate 121 python modules",
                    out=out_file,
                    work_root=repo,
                    bound_thread=W.registry()["threads"][cid],
                    execution_config=None,
                )
        finally:
            for lease_obj in created_leases:
                try:
                    lease_obj.release()
                except Exception:
                    pass
        self.assertEqual(rc, 0)

        # Atlas received ALL 121 genuine paths (NOT 80 preview, NOT 120 truncated!)
        self.assertEqual(sorted(atlas_captured.get("changed_paths") or []), sorted(expected_paths))

        # Discover persisted run_id from change_history & verify full pagination + P0 attribution visibility
        with H.database() as db:
            run_id = db.execute(
                "SELECT json_extract(data,'$.source.runId') FROM changes WHERE thread=? ORDER BY seq DESC LIMIT 1",
                (cid,),
            ).fetchone()[0]
        all_rows, page_sizes, last_page = _paginate_run_summary(cid, run_id)
        self.assertEqual(page_sizes, [100, 21])
        self.assertEqual(sorted(f["path"] for f in all_rows), sorted(expected_paths))
        self.assertFalse(last_page["incomplete"])

        attr = H.turn_attribution_summary(cid, run_id, str(repo))
        self.assertEqual(len(attr["observedPaths"]), 121)
        self.assertIn(H._attribution_path_key("m_120.py"), attr["observedPaths"])


# ============================================================================
# P1-09: Reliable copy/extract baseline + large file (>4 MiB) streaming SHA-256
# ============================================================================


class P109CopyBaselineAndLargeStreamingDigestTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def test_p1_09_reliable_copy_evidence_copy_copy2_and_copy_plus_3_net_diff(self):
        ext_dir = self.root / "ext-p1-09"
        ext_dir.mkdir()
        src = ext_dir / "legacy_100.py"
        src_bytes = "".join(f"row_{i:03d} = {i}\n" for i in range(100)).encode("utf-8")
        src.write_bytes(src_bytes)
        _set_old_mtime(src, 7200.0)

        # 1) Direct diff_workspace_snapshots with reliable imported_baselines
        # Case A: shutil.copy (mtime becomes NOW) -> with baseline -> imported (+0)
        ws1 = self.root / "p1-09-ev-copy"
        ws1.mkdir()
        b1 = WD.snapshot_workspace_files(ws1)
        dst1 = ws1 / "copied.py"
        shutil.copy(src, dst1)
        cap1 = WD.capture_imported_baseline(ws1, dst1)
        assert cap1 is not None
        a1 = WD.snapshot_workspace_files(ws1)
        d1 = WD.diff_workspace_snapshots(b1, a1, ws1, imported_baselines={cap1[0]: cap1[1]})
        self.assertEqual(d1["filesChanged"], 0)
        self.assertEqual(d1["importedCount"], 1)
        self.assertEqual(d1["added"], 0)

        # Case B: shutil.copy2 (mtime preserved) -> with baseline -> imported (+0)
        ws2 = self.root / "p1-09-ev-copy2"
        ws2.mkdir()
        b2 = WD.snapshot_workspace_files(ws2)
        dst2 = ws2 / "copied.py"
        shutil.copy2(src, dst2)
        cap2 = WD.capture_imported_baseline(ws2, dst2)
        assert cap2 is not None
        a2 = WD.snapshot_workspace_files(ws2)
        d2 = WD.diff_workspace_snapshots(b2, a2, ws2, imported_baselines={cap2[0]: cap2[1]})
        self.assertEqual(d2["filesChanged"], 0)
        self.assertEqual(d2["importedCount"], 1)
        self.assertEqual(d2["added"], 0)

        # Case C: copy2 + append 3 lines (+ written_paths) -> ONLY net +3 in diff, history, ranges, and file_page!
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/p1-09-copy-edit"])
        cid = self.t["id"]
        b3 = WD.snapshot_workspace_files(repo)
        dst3 = repo / "copied_edited.py"
        shutil.copy2(src, dst3)
        cap3 = WD.capture_imported_baseline(repo, dst3)
        assert cap3 is not None
        with dst3.open("a", encoding="utf-8") as fh:
            fh.write("extra_1 = 1\nextra_2 = 2\nextra_3 = 3\n")
        a3 = WD.snapshot_workspace_files(repo)
        d3 = WD.diff_workspace_snapshots(
            b3, a3, repo,
            written_paths={str(dst3)},
            imported_baselines={cap3[0]: cap3[1]},
        )
        self.assertEqual(d3["filesChanged"], 1)
        self.assertEqual(d3["added"], 3)
        self.assertEqual(d3["deleted"], 0)
        self.assertEqual(d3["changes"][0]["attribution"], "imported_then_edited")

        # Git collect_worktree_diff also respects imported_baselines -> net +3
        wt3 = WD.collect_worktree_diff(repo, written_paths={str(dst3)}, imported_baselines={cap3[0]: cap3[1]})
        self.assertEqual(wt3["filesChanged"], 1)
        self.assertEqual(wt3["added"], 3)

        # Persisted into change_history -> detail, run_summary, and file_page(diff) ALL report exact +3 -0!
        row3 = H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-p1-09-net3", action_id="act-p1-09-net3", engine="agy",
            files_diff=d3["changes"], branch=d3["branch"], head=d3["head"],
        )
        assert row3 is not None
        det3 = H.detail(cid, row3["id"])
        self.assertEqual(det3["totals"], {"additions": 3, "deletions": 0, "uncounted": 0})
        rs3 = R.run_summary(cid, "run-p1-09-net3", 0)
        self.assertEqual(rs3["totals"], {"additions": 3, "deletions": 0, "uncounted": 0})
        fp_diff = R.file_page(cid, rs3["files"][0]["changeId"], rs3["files"][0]["fileIndex"], rs3["files"][0]["revision"], "diff")
        self.assertEqual(fp_diff["additions"], 3)
        self.assertEqual(fp_diff["deletions"], 0)
        self.assertIn("+extra_1 = 1", fp_diff["text"])

        # 2) End-to-end run_cli_turn observing copy step + edit step -> shutil.copy (+0) and copy+3 (+3)!
        script = self.root / "fake_cli_p1_09.py"
        script.write_text(
            "import json, pathlib, shutil, sys\n"
            "mode, src = sys.argv[1], sys.argv[2]\n"
            "cwd = pathlib.Path.cwd()\n"
            "if mode == 'copy_plain':\n"
            "    dst = cwd / 'via_shutil_copy.py'\n"
            "    shutil.copy(src, dst)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'tool', 'state': 'DONE', 'tool_name': 'run_command', 'tool_info': {'parameters': {'CommandLine': f'python -c \"import shutil; shutil.copy({src!r}, {str(dst)!r})\"'}}}}))\n"
            "    print(json.dumps({'event': 'result', 'result': {'response': 'copied', 'status': 'SUCCESS'}}))\n"
            "elif mode == 'copy_then_edit':\n"
            "    dst = cwd / 'via_copy_then_edit.py'\n"
            "    shutil.copy2(src, dst)\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'tool', 'state': 'DONE', 'tool_name': 'copy_file', 'tool_info': {'parameters': {'source': src, 'destination': str(dst)}}}}))\n"
            "    with dst.open('a', encoding='utf-8') as fh:\n"
            "        fh.write('n1 = 1\\nn2 = 2\\nn3 = 3\\n')\n"
            "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'tool', 'state': 'DONE', 'tool_name': 'edit_file', 'tool_info': {'parameters': {'path': str(dst)}}}}))\n"
            "    print(json.dumps({'event': 'result', 'result': {'response': 'copied and edited', 'status': 'SUCCESS'}}))\n",
            encoding="utf-8",
        )

        class _StubAdapter(CE.AgyAdapter):
            def __init__(self, mode: str):
                super().__init__()
                self._mode = mode

            def build_command(self, exe_path, **kwargs):
                return [sys.executable, str(script), self._mode, str(src)], None

        ws_cli1 = self.root / "cli-p1-09-copy"
        ws_cli1.mkdir()
        with patch.object(CE, "detect_executable", return_value=(sys.executable, True)), \
             patch.object(CE, "get_adapter", return_value=_StubAdapter("copy_plain")), \
             patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res_cp = CE.run_cli_turn(engine_id="agy", prompt="copy file", cwd=ws_cli1, conversation_id=cid, run_id="r-cp-1")
        self.assertTrue(res_cp["ok"], res_cp)
        self.assertEqual(res_cp["diff"]["filesChanged"], 0, res_cp["diff"])
        self.assertEqual(res_cp["diff"]["added"], 0, res_cp["diff"])
        self.assertEqual(res_cp["diff"]["importedCount"], 1, res_cp["diff"])

        ws_cli2 = self.root / "cli-p1-09-copy-edit"
        ws_cli2.mkdir()
        with patch.object(CE, "detect_executable", return_value=(sys.executable, True)), \
             patch.object(CE, "get_adapter", return_value=_StubAdapter("copy_then_edit")), \
             patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res_ce = CE.run_cli_turn(engine_id="agy", prompt="copy and edit", cwd=ws_cli2, conversation_id=cid, run_id="r-cp-2")
        self.assertTrue(res_ce["ok"], res_ce)
        self.assertEqual(res_ce["diff"]["filesChanged"], 1, res_ce["diff"])
        self.assertEqual(res_ce["diff"]["added"], 3, res_ce["diff"])
        self.assertEqual(res_ce["diff"]["deleted"], 0, res_ce["diff"])

        # 3) project_shell.WorkspaceChanges copy & copy+3 attribution
        ws_sh = self.root / "ps-p1-09"
        ws_sh.mkdir()
        staging = self.root / "ps-staging"
        staging.mkdir()
        ws_sh_reg = W.register(str(ws_sh))
        sh_copy_dst = ws_sh / "shell_copied.py"
        sync_cp = PS.WorkspaceChanges(
            ws_sh_reg, staging, set(),
            argv=["cp", str(src), str(sh_copy_dst)],
        )
        sync_cp.capture_base(ws_sh)
        shutil.copy(src, sh_copy_dst)
        sync_cp.collect(ws_sh)
        self.assertIn("shell_copied.py", sync_cp.imported)

        sh_edit_dst = ws_sh / "shell_copy_edit.py"
        staging2 = self.root / "ps-staging-2"
        staging2.mkdir()
        sync_ed = PS.WorkspaceChanges(
            ws_sh_reg, staging2, set(),
            argv=["cp", str(src), str(sh_edit_dst)],
        )
        sync_ed.capture_base(ws_sh)
        shutil.copy(src, sh_edit_dst)
        with sh_edit_dst.open("a", encoding="utf-8") as fh:
            fh.write("s1 = 1\ns2 = 2\ns3 = 3\n")
        sync_ed.collect(ws_sh)
        self.assertNotIn("shell_copy_edit.py", sync_ed.imported)
        self.assertIn("shell_copy_edit.py", sync_ed.imported_baselines)

    def test_p1_09_no_evidence_honesty_timestamps_new_100_and_backdated_write(self):
        ext_dir = self.root / "ext-no-ev"
        ext_dir.mkdir()
        src = ext_dir / "legacy_100.py"
        src.write_text("".join(f"line_{i} = {i}\n" for i in range(100)), encoding="utf-8")
        _set_old_mtime(src, 7200.0)

        # Without copy evidence: shutil.copy (fresh mtime) -> honestly +100 (does NOT guess imported!)
        ws_noev = self.root / "p1-09-no-ev"
        ws_noev.mkdir()
        b = WD.snapshot_workspace_files(ws_noev)
        shutil.copy(src, ws_noev / "no_ev_copy.py")
        shutil.copy2(src, ws_noev / "no_ev_copy2_edit.py")
        with (ws_noev / "no_ev_copy2_edit.py").open("a", encoding="utf-8") as fh:
            fh.write("e1\ne2\ne3\n")
        # Truly new 100-line file
        (ws_noev / "brand_new_100.py").write_text("".join(f"new_{i} = {i}\n" for i in range(100)), encoding="utf-8")
        # Explicit write with backdated mtime -> MUST remain +100
        backdated = ws_noev / "backdated_written.py"
        backdated.write_text("".join(f"bw_{i} = {i}\n" for i in range(100)), encoding="utf-8")
        _set_old_mtime(backdated, 7200.0)

        a = WD.snapshot_workspace_files(ws_noev)
        d = WD.diff_workspace_snapshots(
            b, a, ws_noev,
            written_paths={str(ws_noev / "no_ev_copy2_edit.py"), str(backdated)},
        )
        by_p = {f["path"]: f for f in d["changes"]}
        self.assertEqual(by_p["no_ev_copy.py"]["added"], 100)
        self.assertEqual(by_p["no_ev_copy2_edit.py"]["added"], 103)
        self.assertEqual(by_p["brand_new_100.py"]["added"], 100)
        self.assertEqual(by_p["backdated_written.py"]["added"], 100)

        # Controlled timestamp boundaries around turn_started_at - 2.0s
        ws_ts = self.root / "p1-09-ts"
        ws_ts.mkdir()
        cutoff = 1_700_000_000.0
        b_ts = WD.snapshot_workspace_files(ws_ts)
        for name, mtime in (
            ("before_grace.py", cutoff - 2.05),
            ("exact_grace.py", cutoff - 2.0),
            ("after_grace.py", cutoff - 1.95),
        ):
            fp = ws_ts / name
            fp.write_text("x = 1\ny = 2\n", encoding="utf-8")
            os.utime(fp, (mtime, mtime))
        a_ts = WD.snapshot_workspace_files(ws_ts)
        d_ts = WD.diff_workspace_snapshots(b_ts, a_ts, ws_ts, turn_started_at=cutoff)
        by_ts = {c["path"]: c for c in d_ts["changes"]}
        self.assertEqual(by_ts["before_grace.py"]["status"], "imported")
        self.assertEqual(by_ts["before_grace.py"]["added"], 0)
        self.assertEqual(by_ts["exact_grace.py"]["status"], "added")
        self.assertEqual(by_ts["exact_grace.py"]["added"], 2)
        self.assertEqual(by_ts["after_grace.py"]["status"], "added")
        self.assertEqual(by_ts["after_grace.py"]["added"], 2)

    def test_p1_09_large_files_4mib_boundaries_binary_mtime_error_and_telemetry(self):
        repo = self.setup_code()
        cid = self.t["id"]

        # 1) Plain dir 4,200,000-byte equal-length overwrite A -> B + timing & memory telemetry
        ws = self.root / "p1-09-large-plain"
        ws.mkdir()
        big = ws / "payload_4_2m.dat"
        big.write_bytes(b"A" * 4_200_000)
        sha_a = _sha256_file(big)

        tracemalloc.start()
        t0 = time.perf_counter()
        b_snap = WD.snapshot_workspace_files(ws)
        big.write_bytes(b"B" * 4_200_000)
        sha_b = _sha256_file(big)
        self.assertNotEqual(sha_a, sha_b)
        a_snap = WD.snapshot_workspace_files(ws)
        d_big = WD.diff_workspace_snapshots(b_snap, a_snap, ws)
        elapsed = time.perf_counter() - t0
        _cur_mem, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        print(
            f"[P1-09 TELEMETRY 4.2MB] elapsed={elapsed:.3f}s "
            f"bytesRead={d_big['scanStats']['bytesRead']} "
            f"peakMemMiB={peak_mem / (1024 * 1024):.2f}",
            flush=True,
        )
        self.assertEqual(d_big["filesChanged"], 1)
        self.assertEqual(d_big["changes"][0]["path"], "payload_4_2m.dat")
        self.assertEqual(d_big["changes"][0]["status"], "modified")
        self.assertEqual(d_big["changes"][0]["added"], 0)
        self.assertEqual(d_big["changes"][0]["deleted"], 0)
        self.assertEqual(d_big["changes"][0]["beforeBytes"]["hash"], sha_a)
        self.assertEqual(d_big["changes"][0]["afterBytes"]["hash"], sha_b)
        # Peak memory stays bounded (does not retain multiple copies of 4.2 MB bodies)
        self.assertLess(peak_mem, 20 * 1024 * 1024)

        # Persisted in change_history -> modified, uncounted=1, zero fabricated text lines
        row_big = H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-big-42m", action_id="act-big-42m", engine="agy",
            files_diff=d_big["changes"],
        )
        assert row_big is not None
        det_big = H.detail(cid, row_big["id"])
        self.assertEqual(det_big["files"][0]["status"], "modified")
        self.assertEqual(det_big["totals"], {"additions": 0, "deletions": 0, "uncounted": 1})

        # 2) Unchanged content with touched mtime -> NOT reported changed
        new_ts = time.time() + 60.0
        os.utime(big, (new_ts, new_ts))
        a_touch = WD.snapshot_workspace_files(ws)
        d_touch = WD.diff_workspace_snapshots(a_snap, a_touch, ws)
        self.assertEqual(d_touch["filesChanged"], 0)
        self.assertEqual(d_touch["changes"], [])
        self.assertFalse(d_touch["incomplete"])

        # 3) Exact boundaries: 4 MiB - 1, 4 MiB, 4 MiB + 1, and large binary (with \x00)
        ws_b = self.root / "p1-09-bounds"
        ws_b.mkdir()
        specs = [
            ("minus1.txt", SIZE_4M_MINUS_1, b"a", b"b"),
            ("exact4m.txt", SIZE_4M_EXACT, b"c", b"d"),
            ("plus1.txt", SIZE_4M_PLUS_1, b"e", b"f"),
            ("plus1.bin", SIZE_4M_PLUS_1, b"\x00\x01", b"\x00\x02"),
            ("small.bin", 128, b"\x00A", b"\x00B"),
        ]
        for fname, sz, pat_a, _pat_b in specs:
            buf = (pat_a * ((sz // len(pat_a)) + 1))[:sz]
            (ws_b / fname).write_bytes(buf)
        b_bnd = WD.snapshot_workspace_files(ws_b)
        self.assertEqual(b_bnd["files"]["minus1.txt"]["kind"], "file")
        self.assertEqual(b_bnd["files"]["exact4m.txt"]["kind"], "file")
        self.assertEqual(b_bnd["files"]["plus1.txt"]["kind"], "large")
        self.assertEqual(b_bnd["files"]["plus1.bin"]["kind"], "large")
        self.assertTrue(b_bnd["files"]["plus1.bin"]["bytes"]["binary"])

        for fname, sz, _pat_a, pat_b in specs:
            buf = (pat_b * ((sz // len(pat_b)) + 1))[:sz]
            (ws_b / fname).write_bytes(buf)
        a_bnd = WD.snapshot_workspace_files(ws_b)
        d_bnd = WD.diff_workspace_snapshots(b_bnd, a_bnd, ws_b)
        by_b = {c["path"]: c for c in d_bnd["changes"]}
        self.assertEqual(set(by_b.keys()), {s[0] for s in specs})
        for fname, *_ in specs:
            self.assertEqual(by_b[fname]["status"], "modified")
        # Binary and >4MiB large files NEVER fabricate text line counts
        for no_lines in ("plus1.txt", "plus1.bin", "small.bin"):
            self.assertEqual(by_b[no_lines]["added"], 0)
            self.assertEqual(by_b[no_lines]["deleted"], 0)

        # 4) Digest read error on large file MUST NOT falsely report equal/no-change
        with patch.object(WD, "_stream_sha256_file", side_effect=PermissionError("locked large file")):
            a_err = WD.snapshot_workspace_files(ws)
            d_err = WD.diff_workspace_snapshots(a_snap, a_err, ws)
        self.assertTrue(d_err["incomplete"])
        self.assertIn("payload_4_2m.dat", d_err["unverifiedPaths"])
        self.assertNotEqual(d_err["summary"], "无改动")
        self.assertTrue(any(i["code"] == "digest_read_failed" for i in d_err["scanIssues"]))


if __name__ == "__main__":
    unittest.main()
