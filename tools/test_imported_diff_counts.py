"""Unit tests for pre-existing imported file detection, diff counts, persistence, and rewind."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from loop import change_history as H
from loop import change_ranges as R
from loop import cli_engines as CE
from loop import turn_rewind as TR
from loop import workbench as W
from loop import workbench_protocol as WP
from loop.engines import workspace_diff as WD
from tools import test_agent_code as A
from tools.test_conversations import ConversationFixture


_ROOT = Path(__file__).resolve().parents[1]


def _set_old_mtime(path: Path, seconds_ago: float = 3600.0) -> float:
    ts = time.time() - seconds_ago
    os.utime(path, (ts, ts))
    return ts


def _init_git_repo(repo: Path) -> str:
    git_exe = W.git_exe() or os.environ.get("HARNESS_GIT")
    if not git_exe:
        raise unittest.SkipTest("git executable unavailable")
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test Author",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test Author",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run([git_exe, "-C", str(repo), "init"], check=True, capture_output=True, env=env)
    subprocess.run([git_exe, "-C", str(repo), "config", "user.name", "Test Author"], check=True, capture_output=True, env=env)
    subprocess.run([git_exe, "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True, env=env)
    (repo / "base.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    subprocess.run([git_exe, "-C", str(repo), "add", "base.py"], check=True, capture_output=True, env=env)
    subprocess.run([git_exe, "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True, env=env)
    return git_exe


def _load_run_task_module(name: str = "modot_run_task_imported_test"):
    spec = importlib.util.spec_from_file_location(name, _ROOT / "bin" / "run-task.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class WorkspaceDiffImportedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_fs_mode_copied_legacy_files_marked_imported_with_zero_lines(self):
        ws = self.root / "plain-ws"
        ws.mkdir()
        (ws / "existing.txt").write_text("keep\n", encoding="utf-8")

        before = WD.snapshot_workspace_files(ws)
        self.assertEqual(before["mode"], "fs")
        self.assertIsInstance(before.get("capturedAt"), float)
        self.assertIsInstance(before["files"]["existing.txt"].get("mtime"), float)

        for idx in range(22):
            fp = ws / f"legacy_{idx:02d}.py"
            fp.write_text("".join(f"row_{idx}_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)

        after = WD.snapshot_workspace_files(ws)
        diff = WD.diff_workspace_snapshots(before, after, ws)

        self.assertEqual(diff["filesChanged"], 0)
        self.assertEqual(diff["changedCount"], 0)
        self.assertEqual(diff["importedCount"], 22)
        self.assertEqual(diff["added"], 0)
        self.assertEqual(diff["deleted"], 0)
        self.assertEqual(diff["removed"], 0)
        self.assertEqual(diff["summary"], "引入 22 个文件")
        self.assertEqual(diff["patch"], "")
        self.assertEqual(len(diff["files"]), 22)
        self.assertEqual(len(diff["changes"]), 22)
        for item in diff["changes"]:
            self.assertEqual(item["status"], "imported")
            self.assertEqual(item["attribution"], "imported_existing_file")
            self.assertTrue(item["imported"])
            self.assertEqual(item["added"], 0)
            self.assertEqual(item["deleted"], 0)
            self.assertIsNone(item["beforeBytes"])
            self.assertIsInstance(item["afterBytes"], bytes)
            self.assertEqual(item["importedLines"], 100)

    def test_git_mode_copied_legacy_files_and_worktree_diff(self):
        repo = self.root / "git-ws"
        repo.mkdir()
        git_exe = _init_git_repo(repo)
        before = WD.snapshot_workspace_files(repo)
        self.assertEqual(before["mode"], "git")
        self.assertIsInstance(before.get("capturedAt"), float)

        for idx in range(5):
            fp = repo / f"copied_{idx}.py"
            fp.write_text("".join(f"x_{n} = {n}\n" for n in range(50)), encoding="utf-8")
            _set_old_mtime(fp, 3600.0)

        after = WD.snapshot_workspace_files(repo)
        turn_diff = WD.diff_workspace_snapshots(before, after, repo)
        self.assertEqual(turn_diff["filesChanged"], 0)
        self.assertEqual(turn_diff["importedCount"], 5)
        self.assertEqual(turn_diff["added"], 0)
        self.assertEqual(turn_diff["patch"], "")

        wt_diff = WD.collect_worktree_diff(
            repo,
            imported_paths=turn_diff["importedPaths"],
        )
        self.assertTrue(wt_diff["available"])
        self.assertEqual(wt_diff["filesChanged"], 0)
        self.assertEqual(wt_diff["importedCount"], 5)
        self.assertEqual(wt_diff["added"], 0)
        self.assertEqual(wt_diff["removed"], 0)
        self.assertEqual(wt_diff["summary"], "引入 5 个文件")
        self.assertTrue(all(f["status"] == "imported" and f["added"] == 0 for f in wt_diff["files"]))

        # Staging copied files still respects imported_paths
        subprocess.run([git_exe, "-C", str(repo), "add", "copied_0.py"], check=True, capture_output=True)
        wt_staged = WD.collect_worktree_diff(repo, imported_paths=turn_diff["importedPaths"])
        self.assertEqual(wt_staged["filesChanged"], 0)
        self.assertEqual(wt_staged["importedCount"], 5)
        self.assertEqual(wt_staged["added"], 0)

        # Even if committed during the turn, diff_workspace_snapshots still classifies as imported
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Test Author",
            GIT_AUTHOR_EMAIL="test@example.com",
            GIT_COMMITTER_NAME="Test Author",
            GIT_COMMITTER_EMAIL="test@example.com",
        )
        subprocess.run([git_exe, "-C", str(repo), "add", "."], check=True, capture_output=True, env=env)
        subprocess.run([git_exe, "-C", str(repo), "commit", "-m", "import files"], check=True, capture_output=True, env=env)
        after_commit = WD.snapshot_workspace_files(repo)
        commit_diff = WD.diff_workspace_snapshots(before, after_commit, repo)
        self.assertEqual(commit_diff["filesChanged"], 0)
        self.assertEqual(commit_diff["importedCount"], 5)
        self.assertEqual(commit_diff["added"], 0)

    def test_mixed_turn_counts_only_genuine_and_orders_genuine_first(self):
        ws = self.root / "mixed-ws"
        ws.mkdir()
        (ws / "z_mod.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")

        before = WD.snapshot_workspace_files(ws)
        # 20 copied legacy files alphabetically BEFORE z_mod.py and z_new.py
        for idx in range(20):
            fp = ws / f"a_legacy_{idx:02d}.py"
            fp.write_text("".join(f"legacy_line_{n} = {n}\n" for n in range(80)), encoding="utf-8")
            _set_old_mtime(fp, 5400.0)

        # 1 genuine new 15-line file + 1 modified file (+2 -1)
        (ws / "z_new.py").write_text("".join(f"new_line_{n} = {n}\n" for n in range(15)), encoding="utf-8")
        (ws / "z_mod.py").write_text("a = 1\nb = 20\nb2 = 21\nc = 3\n", encoding="utf-8")

        after = WD.snapshot_workspace_files(ws)
        diff = WD.diff_workspace_snapshots(before, after, ws)

        self.assertEqual(diff["filesChanged"], 2)
        self.assertEqual(diff["importedCount"], 20)
        self.assertEqual(diff["added"], 17)
        self.assertEqual(diff["deleted"], 1)
        self.assertEqual(diff["summary"], "+17 -1")
        # Genuine files come FIRST before legacy files
        self.assertEqual([f["path"] for f in diff["files"][:2]], ["z_mod.py", "z_new.py"])
        self.assertEqual([c["path"] for c in diff["changes"][:2]], ["z_mod.py", "z_new.py"])
        self.assertTrue(all(f["status"] == "imported" for f in diff["files"][2:]))
        self.assertIn("z_new.py", diff["patch"])
        self.assertNotIn("a_legacy_00.py", diff["patch"])

    def test_genuine_edits_not_truncated_when_many_imported_files_exist(self):
        ws = self.root / "many-imports"
        ws.mkdir()
        before = WD.snapshot_workspace_files(ws)
        for idx in range(95):
            fp = ws / f"a_old_{idx:03d}.txt"
            fp.write_text("legacy content\n" * 20, encoding="utf-8")
            _set_old_mtime(fp, 86400.0)
        (ws / "z_genuine.py").write_text("print('hi')\nprint('ok')\n", encoding="utf-8")

        after = WD.snapshot_workspace_files(ws)
        diff = WD.diff_workspace_snapshots(before, after, ws)
        self.assertEqual(diff["filesChanged"], 1)
        self.assertEqual(diff["importedCount"], 95)
        self.assertEqual(diff["added"], 2)
        self.assertEqual(len(diff["files"]), 80)
        self.assertEqual(diff["files"][0]["path"], "z_genuine.py")
        self.assertEqual(diff["files"][0]["status"], "added")
        self.assertEqual(len(diff["importedPaths"]), 95)

    def test_written_paths_override_backdated_mtime_and_fresh_shell_file_counted(self):
        ws = self.root / "written-ws"
        ws.mkdir()
        before = WD.snapshot_workspace_files(ws)

        # Backdated file explicitly written by a CLI write tool -> must still be "added"
        backdated = ws / "src" / "created_by_tool.py"
        backdated.parent.mkdir(parents=True, exist_ok=True)
        backdated.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        _set_old_mtime(backdated, 86400.0)

        # Fresh file created via shell (mtime >= turn_started_at, NOT in written_paths) -> must be "added"
        fresh = ws / "fresh_shell.py"
        fresh.write_text("x = 1\ny = 2\n", encoding="utf-8")

        after = WD.snapshot_workspace_files(ws)
        diff = WD.diff_workspace_snapshots(
            before,
            after,
            ws,
            written_paths={str(backdated)},
        )
        self.assertEqual(diff["filesChanged"], 2)
        self.assertEqual(diff["importedCount"], 0)
        self.assertEqual(diff["added"], 6)
        by_path = {f["path"]: f for f in diff["files"]}
        self.assertEqual(by_path["src/created_by_tool.py"]["status"], "added")
        self.assertEqual(by_path["src/created_by_tool.py"]["added"], 4)
        self.assertEqual(by_path["fresh_shell.py"]["status"], "added")
        self.assertEqual(by_path["fresh_shell.py"]["added"], 2)

    def test_cli_turn_state_extracts_written_paths_only_from_write_tools(self):
        ws = self.root / "step-ws"
        ws.mkdir()
        abs_target = str(ws / "pkg" / "mod.py")

        self.assertEqual(
            CE._extract_written_paths_from_step(
                {"type": "step", "tool": "write_to_file", "kind": "edit", "args": {"TargetFile": abs_target}},
                str(ws),
            ),
            ["pkg/mod.py"],
        )
        self.assertEqual(
            CE._extract_written_paths_from_step(
                {"type": "step", "tool": "edit_file", "kind": "edit", "args": {"files": ["a.py", "./sub/b.py"]}},
                str(ws),
            ),
            ["a.py", "sub/b.py"],
        )
        self.assertEqual(
            CE._extract_written_paths_from_step(
                {
                    "type": "step",
                    "tool": "apply_patch",
                    "kind": "edit",
                    "args": {"patch": "*** Begin Patch\n*** Add File: new_file.py\n+hello\n*** End Patch"},
                },
                str(ws),
            ),
            ["new_file.py"],
        )
        # Shell commands (e.g. Copy-Item / cp -p) must NOT populate written_paths
        self.assertEqual(
            CE._extract_written_paths_from_step(
                {"type": "step", "tool": "run_command", "kind": "run", "args": {"CommandLine": "Copy-Item src dest"}},
                str(ws),
            ),
            [],
        )

    def test_large_and_binary_preexisting_files_marked_imported(self):
        ws = self.root / "bin-ws"
        ws.mkdir()
        before = WD.snapshot_workspace_files(ws)
        bin_fp = ws / "asset.bin"
        bin_fp.write_bytes(b"\x00\x01\x02\x03binary-data")
        _set_old_mtime(bin_fp, 3600.0)
        large_fp = ws / "big.txt"
        large_fp.write_text("x" * 200, encoding="utf-8")
        _set_old_mtime(large_fp, 3600.0)

        with patch.object(WD, "_WS_SNAP_MAX_FILE_BYTES", 64):
            after = WD.snapshot_workspace_files(ws)
            diff = WD.diff_workspace_snapshots(before, after, ws)
        self.assertEqual(diff["filesChanged"], 0)
        self.assertEqual(diff["importedCount"], 2)
        self.assertEqual(diff["added"], 0)
        self.assertTrue(all(c["status"] == "imported" for c in diff["changes"]))


class ChangeHistoryRangesAndRewindImportedTests(ConversationFixture, unittest.TestCase):
    setup_code = A.AgentCodeTests.setup_code
    grant = A.AgentCodeTests.grant

    def test_external_cli_history_ranges_and_file_view_exclude_imported_lines(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/imported-test"])

        before = WD.snapshot_workspace_files(repo)
        for idx in range(20):
            fp = repo / f"a_legacy_{idx:02d}.py"
            fp.write_text("".join(f"old_{idx}_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
        (repo / "z_written.py").write_text("".join(f"gen_{n} = {n}\n" for n in range(15)), encoding="utf-8")
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# note\n", encoding="utf-8")
        after = WD.snapshot_workspace_files(repo)
        turn_diff = WD.diff_workspace_snapshots(before, after, repo)

        row = H.record_external_cli_changes(
            self.t["id"],
            self.r,
            self.ws,
            run_id="run-imp-1",
            action_id="act-imp-1",
            engine="agy",
            model="test-model",
            files_diff=turn_diff["changes"],
            branch=turn_diff["branch"],
            head=turn_diff["head"],
        )
        self.assertIsNotNone(row)
        detail = H.detail(self.t["id"], row["id"])
        self.assertEqual(detail["totals"]["imported"], 20)
        # calc.py had 2 lines originally -> replaced with 3 lines (additions <= 3) + z_written.py 15 lines
        self.assertLess(detail["totals"]["additions"], 25)
        self.assertGreaterEqual(detail["totals"]["additions"], 15)

        summary = R.run_summary(self.t["id"], "run-imp-1", 0)
        self.assertEqual(summary["fileCount"], 22)
        self.assertEqual(summary["totals"]["imported"], 20)
        self.assertEqual(summary["totals"]["additions"], detail["totals"]["additions"])
        self.assertEqual(summary["totals"]["uncounted"], 0)
        # Genuine edits ordered first
        genuine_paths = {f["path"] for f in summary["files"][:2]}
        self.assertEqual(genuine_paths, {"calc.py", "z_written.py"})
        imported_rows = summary["files"][2:]
        self.assertEqual(len(imported_rows), 20)
        for imp in imported_rows:
            self.assertEqual(imp["status"], "imported")
            self.assertEqual(imp["attribution"], "imported_existing_file")
            self.assertEqual(imp["additions"], 0)
            self.assertEqual(imp["deletions"], 0)

        # Opening an imported file in CodeReviewDrawer works for both after and diff views
        first_imp = imported_rows[0]
        after_page = R.file_page(
            self.t["id"], first_imp["changeId"], first_imp["fileIndex"], first_imp["revision"], "after"
        )
        self.assertIn("old_0_0 = 0", after_page["text"])
        diff_page = R.file_page(
            self.t["id"], first_imp["changeId"], first_imp["fileIndex"], first_imp["revision"], "diff"
        )
        self.assertEqual(diff_page["additions"], 0)
        self.assertEqual(diff_page["deletions"], 0)
        self.assertIn("+old_0_0 = 0", diff_page["text"])

        # imported_paths_for_conversation tracks imported files and clears once modified in a later turn
        tracked = H.imported_paths_for_conversation(self.t["id"], str(repo))
        self.assertEqual(len(tracked), 20)
        self.assertIn("a_legacy_00.py", tracked)

        before2 = WD.snapshot_workspace_files(repo)
        (repo / "a_legacy_00.py").write_text("edited_line = 999\n", encoding="utf-8")
        after2 = WD.snapshot_workspace_files(repo)
        turn_diff2 = WD.diff_workspace_snapshots(before2, after2, repo)
        H.record_external_cli_changes(
            self.t["id"],
            self.r,
            self.ws,
            run_id="run-imp-2",
            action_id="act-imp-2",
            engine="agy",
            files_diff=turn_diff2["changes"],
        )
        tracked2 = H.imported_paths_for_conversation(self.t["id"], str(repo))
        self.assertNotIn("a_legacy_00.py", tracked2)
        self.assertEqual(len(tracked2), 19)

    def test_imported_only_run_summary_has_zero_additions(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/imported-only"])
        before = WD.snapshot_workspace_files(repo)
        for idx in range(4):
            fp = repo / f"doc_{idx}.md"
            fp.write_text("# heading\n" + ("body line\n" * 40), encoding="utf-8")
            _set_old_mtime(fp, 10800.0)
        after = WD.snapshot_workspace_files(repo)
        turn_diff = WD.diff_workspace_snapshots(before, after, repo)
        H.record_external_cli_changes(
            self.t["id"], self.r, self.ws,
            run_id="run-only-imp", action_id="act-only-imp", engine="codex",
            files_diff=turn_diff["changes"],
        )
        summary = R.run_summary(self.t["id"], "run-only-imp", 0)
        self.assertEqual(summary["fileCount"], 4)
        self.assertEqual(summary["totals"], {"additions": 0, "deletions": 0, "uncounted": 0, "imported": 4})
        self.assertEqual(len(summary["changedFileFrames"]), 1)

    def test_native_change_history_finish_detects_imported_files(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/native-check"])
        op = dict(id=uuid.uuid4().hex, operation="check", source=dict(actionId="act-chk", runId="run-chk"), target={})
        cid = H.prepare(self.t["id"], self.r, self.ws, op)
        copied = repo / "copied_by_shell.py"
        copied.write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
        _set_old_mtime(copied, 3600.0)
        fresh = repo / "generated_by_shell.py"
        fresh.write_text("g = 1\nh = 2\n", encoding="utf-8")
        sealed = H.finish(self.t["id"], cid, self.ws)
        by_path = {f["path"]: f for f in sealed["files"]}
        self.assertEqual(by_path["copied_by_shell.py"]["status"], "imported")
        self.assertEqual(by_path["copied_by_shell.py"]["attribution"], "imported_existing_file")
        self.assertEqual(by_path["generated_by_shell.py"]["status"], "added")
        # Explicit imported_paths parameter (used by project_shell.WorkspaceChanges)
        op2 = dict(
            id=uuid.uuid4().hex,
            operation="write",
            source=dict(actionId="act-sh", runId="run-sh"),
            target=dict(relative_paths=["sandbox_copied.py"]),
        )
        cid2 = H.prepare(self.t["id"], self.r, self.ws, op2, targets_only=True)
        sb = repo / "sandbox_copied.py"
        raw = b"one\ntwo\nthree\n"
        sb.write_bytes(raw)
        sealed2 = H.finish(
            self.t["id"],
            cid2,
            self.ws,
            verified=[dict(path="sandbox_copied.py", before=None, after=W.digest(raw))],
            imported_paths={"sandbox_copied.py"},
        )
        self.assertEqual(sealed2["files"][0]["status"], "imported")
        self.assertEqual(sealed2["files"][0]["attribution"], "imported_existing_file")

    def test_turn_rewind_handles_imported_files_cleanly(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/rewind-imp"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)

        TR.capture_turn_checkpoint(run_dir, "run-rw-1", [repo], conversation_id=cid)
        before = WD.snapshot_workspace_files(repo)
        imp = repo / "imported_legacy.py"
        imp.write_text("line\n" * 60, encoding="utf-8")
        _set_old_mtime(imp, 7200.0)
        after = WD.snapshot_workspace_files(repo)
        turn_diff = WD.diff_workspace_snapshots(before, after, repo)
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-rw-1", action_id="act-rw-1", engine="agy",
            files_diff=turn_diff["changes"],
        )
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "run_id": "run-rw-1", "act": "user", "text": "import files"}, ensure_ascii=False) + "\n"
            # An old mtime by itself is not evidence that the CLI imported this file.
            + json.dumps({"seq": 2, "run_id": "run-rw-1", "act": "tool", "tool": "import_file",
                          "kind": "edit", "args": {"path": imp.name}, "state": "completed", "ok": True}) + "\n",
            encoding="utf-8",
        )

        code, body = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, body)
        self.assertFalse(imp.exists(), "Rewind should remove imported file cleanly")

        code_u, body_u = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": body["rewindId"]})
        self.assertEqual(code_u, 200, body_u)
        self.assertTrue(imp.exists(), "Undo rewind should restore imported file")

    def test_run_task_last_diff_summary_preserves_imported_count_and_zero_added(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/run-task-imp"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)
        task_file = run_dir / "task.md"
        task_file.write_text("copy existing files", encoding="utf-8")
        out_file = run_dir / "out.md"

        rt_mod = _load_run_task_module()

        def fake_cli_turn(**kwargs):
            cwd = Path(kwargs["cwd"])
            before = WD.snapshot_workspace_files(cwd)
            for idx in range(5):
                fp = cwd / f"legacy_{idx}.py"
                fp.write_text("".join(f"v_{n} = {n}\n" for n in range(50)), encoding="utf-8")
                _set_old_mtime(fp, 7200.0)
            after = WD.snapshot_workspace_files(cwd)
            td = WD.diff_workspace_snapshots(before, after, cwd)
            gd = WD.collect_worktree_diff(cwd, imported_paths=td["importedPaths"])
            return {
                "ok": True,
                "text": "copied 5 legacy files",
                "turnChanges": td["changes"],
                "diff": gd,
                "usage": {},
                "metrics": {},
            }

        args = rt_mod._parse_cli_args([
            "--task", str(task_file),
            "--out", str(out_file),
            "--session", str(run_dir),
            "--cwd", str(repo),
        ])
        self.assertIsNotNone(args)
        created_leases = []
        orig_lease = rt_mod.Lease

        def _capture_lease(*la, **lkw):
            obj = orig_lease(*la, **lkw)
            created_leases.append(obj)
            return obj

        try:
            with patch.object(rt_mod, "Lease", side_effect=_capture_lease), \
                 patch.object(rt_mod.atexit, "register", side_effect=lambda fn, *a, **kw: fn), \
                 patch.object(CE, "run_cli_turn", side_effect=fake_cli_turn):
                rc = rt_mod._execute_external_cli_engine(
                    args,
                    {"kind": "cli", "engine": "agy", "model": "test"},
                    task_p=task_file,
                    trace=None,
                    resume_p=None,
                    session_p=run_dir,
                    task="copy existing files",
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
        lds = W.registry()["threads"][cid].get("lastDiffSummary")
        self.assertIsNotNone(lds)
        self.assertEqual(lds["filesChanged"], 0)
        self.assertEqual(lds["added"], 0)
        self.assertEqual(lds["removed"], 0)
        self.assertEqual(lds["importedCount"], 5)

    def test_run_cli_turn_end_to_end_preserves_imported_across_turns(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/cli-e2e-imp"])
        cid = self.t["id"]

        script = self.root / "fake_cli.py"
        script.write_text(
            "import json, os, pathlib, sys, time\n"
            "mode = sys.argv[1]\n"
            "cwd = pathlib.Path.cwd()\n"
            "if mode == 'import':\n"
            "    old = time.time() - 7200.0\n"
            "    for i in range(4):\n"
            "        p = cwd / f'copied_{i}.py'\n"
            "        p.write_text(''.join(f'old_{n} = {n}\\n' for n in range(40)), encoding='utf-8')\n"
            "        os.utime(p, (old, old))\n"
            "    print(json.dumps({'type': 'result', 'response': 'imported 4 files', 'status': 'SUCCESS'}))\n"
            "elif mode == 'edit':\n"
            "    p = cwd / 'genuine_new.py'\n"
            "    p.write_text(''.join(f'new_{n} = {n}\\n' for n in range(8)), encoding='utf-8')\n"
            "    print(json.dumps({'type': 'step', 'step_update': {'type': 'tool', 'state': 'completed', 'tool_name': 'write_to_file', 'tool_info': {'parameters': {'TargetFile': str(p)}}}}))\n"
            "    print(json.dumps({'type': 'result', 'response': 'wrote genuine file', 'status': 'SUCCESS'}))\n",
            encoding="utf-8",
        )

        class _StubAdapter(CE.AgyAdapter):
            def __init__(self, mode: str):
                super().__init__()
                self._mode = mode

            def build_command(self, exe_path, **kwargs):
                return [sys.executable, str(script), self._mode], None

        with patch.object(CE, "detect_executable", return_value=(sys.executable, True)), \
             patch.object(CE, "get_adapter", return_value=_StubAdapter("import")), \
             patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res1 = CE.run_cli_turn(
                engine_id="agy",
                prompt="import legacy files",
                cwd=repo,
                conversation_id=cid,
                run_id="run-e2e-1",
            )
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(res1["diff"]["filesChanged"], 0)
        self.assertEqual(res1["diff"]["added"], 0)
        self.assertEqual(res1["diff"]["importedCount"], 4)
        self.assertEqual(len(res1["turnChanges"]), 4)
        self.assertTrue(all(c["status"] == "imported" for c in res1["turnChanges"]))

        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-e2e-1", action_id="act-e2e-1", engine="agy",
            files_diff=res1["turnChanges"],
        )

        # Turn 2 genuinely writes 1 new 8-line file while the 4 legacy files remain untracked
        with patch.object(CE, "detect_executable", return_value=(sys.executable, True)), \
             patch.object(CE, "get_adapter", return_value=_StubAdapter("edit")), \
             patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res2 = CE.run_cli_turn(
                engine_id="agy",
                prompt="write genuine file",
                cwd=repo,
                conversation_id=cid,
                run_id="run-e2e-2",
            )
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["diff"]["filesChanged"], 1)
        self.assertEqual(res2["diff"]["added"], 8)
        self.assertEqual(res2["diff"]["importedCount"], 4)
        self.assertEqual(res2["diff"]["files"][0]["path"], "genuine_new.py")

    def test_protocol_schema_has_optional_imported_fields(self):
        defs = WP.SCHEMA["$defs"]
        ct = defs["ChangeTotals"]
        self.assertNotIn("imported", ct["required"])
        self.assertEqual(ct["properties"]["imported"], {"type": "number"})

        wds = defs["WorktreeDiffSummary"]
        self.assertNotIn("importedCount", wds["required"])
        self.assertEqual(wds["properties"]["importedCount"], {"type": "number"})

        schema_json = json.loads((_ROOT / "harness" / "workbench-v2.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(schema_json["$defs"]["ChangeTotals"], ct)
        self.assertEqual(schema_json["$defs"]["WorktreeDiffSummary"], wds)

    def test_over_120_imported_files_multi_turn_no_leak(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/many-imp-multi"])
        cid = self.t["id"]

        before1 = WD.snapshot_workspace_files(repo)
        for idx in range(135):
            fp = repo / f"a_legacy_{idx:03d}.py"
            fp.write_text("".join(f"row_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
        (repo / "z_gen.py").write_text("".join(f"g_{n} = {n}\n" for n in range(5)), encoding="utf-8")
        after1 = WD.snapshot_workspace_files(repo)
        td1 = WD.diff_workspace_snapshots(before1, after1, repo)

        self.assertEqual(td1["filesChanged"], 1)
        self.assertEqual(td1["importedCount"], 135)
        self.assertEqual(td1["added"], 5)
        self.assertEqual(len(td1["changes"]), 136)
        self.assertEqual(td1["changes"][0]["path"], "z_gen.py")

        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-many-1", action_id="act-many-1", engine="agy",
            files_diff=td1["changes"],
        )
        summary1 = R.run_summary(cid, "run-many-1", 0)
        self.assertEqual(summary1["fileCount"], 136)
        self.assertEqual(summary1["totals"], {"additions": 5, "deletions": 0, "uncounted": 0, "imported": 135})
        self.assertEqual(summary1["files"][0]["path"], "z_gen.py")

        tracked = H.imported_paths_for_conversation(cid, str(repo))
        self.assertEqual(len(tracked), 135)

        # Turn 2 writes 1 genuine 3-line file; none of the 135 imported files may leak into added
        (repo / "turn2_new.py").write_text("a = 1\nb = 2\nc = 3\n", encoding="utf-8")
        wt2 = WD.collect_worktree_diff(repo, imported_paths=tracked)
        self.assertEqual(wt2["filesChanged"], 2)
        self.assertEqual(wt2["added"], 8)
        self.assertEqual(wt2["removed"], 0)
        self.assertEqual(wt2["importedCount"], 135)
        self.assertEqual({f["path"] for f in wt2["files"][:2]}, {"z_gen.py", "turn2_new.py"})

    def test_shared_conversations_inspect_diff_preserves_imported_git_and_non_git(self):
        from loop import shared_conversations as SC

        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/inspect-diff-imp"])
        cid = self.t["id"]

        before = WD.snapshot_workspace_files(repo)
        for idx in range(5):
            fp = repo / f"legacy_insp_{idx}.py"
            fp.write_text("".join(f"x_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
        after = WD.snapshot_workspace_files(repo)
        td = WD.diff_workspace_snapshots(before, after, repo)
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-insp-1", action_id="act-insp-1", engine="agy",
            files_diff=td["changes"],
        )

        inspected = SC.inspect_diff(cid, cid)
        self.assertTrue(inspected["available"])
        self.assertEqual(inspected["filesChanged"], 0)
        self.assertEqual(inspected["added"], 0)
        self.assertEqual(inspected["removed"], 0)
        self.assertEqual(inspected["importedCount"], 5)
        self.assertEqual(inspected["summary"], "引入 5 个文件")
        lds = W.registry()["threads"][cid]["lastDiffSummary"]
        self.assertEqual(lds["filesChanged"], 0)
        self.assertEqual(lds["added"], 0)
        self.assertEqual(lds["removed"], 0)
        self.assertEqual(lds["importedCount"], 5)

        # Non-Git fallback preserves importedCount and clean Chinese summary
        plain = self.root / "non-git-inspect"
        plain.mkdir()
        W.change_registry(lambda reg: reg["threads"][cid].__setitem__(
            "lastDiffSummary",
            {
                "available": True,
                "filesChanged": 0,
                "added": 0,
                "removed": 0,
                "importedCount": 7,
                "branch": "",
                "files": [{"path": "old.py", "status": "imported"}],
            },
        ))
        with patch.object(CE, "collect_worktree_diff", return_value={"available": False, "reason": "not git"}):
            inspected_ng = SC.inspect_diff(cid, cid)
        self.assertTrue(inspected_ng["available"])
        self.assertEqual(inspected_ng["filesChanged"], 0)
        self.assertEqual(inspected_ng["added"], 0)
        self.assertEqual(inspected_ng["importedCount"], 7)
        self.assertEqual(inspected_ng["summary"], "引入 7 个文件")

    def test_turn_rewind_later_turn_preserves_turn1_imported_summary(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/rewind-later-imp"])
        cid = self.t["id"]
        run_dir = self.root / cid
        run_dir.mkdir(parents=True, exist_ok=True)

        # Turn 1 imports 5 legacy files (100 lines each); stage 1 of them to verify diff-index doesn't leak staged lines
        TR.capture_turn_checkpoint(run_dir, "run-t1", [repo], conversation_id=cid)
        before1 = WD.snapshot_workspace_files(repo)
        for idx in range(5):
            fp = repo / f"t1_legacy_{idx}.py"
            fp.write_text("".join(f"l_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
        W.safe_git(self.ws, ["add", "t1_legacy_0.py"])
        after1 = WD.snapshot_workspace_files(repo)
        td1 = WD.diff_workspace_snapshots(before1, after1, repo)
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-t1", action_id="act-t1", engine="agy",
            files_diff=td1["changes"],
        )

        # Turn 2 edits calc.py
        TR.capture_turn_checkpoint(run_dir, "run-t2", [repo], conversation_id=cid)
        before2 = WD.snapshot_workspace_files(repo)
        orig_calc = (repo / "calc.py").read_text(encoding="utf-8")
        (repo / "calc.py").write_text(orig_calc + "# turn 2 edit\n", encoding="utf-8")
        after2 = WD.snapshot_workspace_files(repo, reference=before2)
        H.record_external_cli_changes(
            cid, self.r, self.ws, run_id="run-t2", action_id="act-t2", engine="agy",
            files_diff=WD.diff_workspace_snapshots(before2, after2, repo)["changes"],
        )
        (run_dir / "events.jsonl").write_text(
            json.dumps({"seq": 1, "run_id": "run-t1", "act": "user", "text": "import"}, ensure_ascii=False) + "\n"
            + json.dumps({"seq": 2, "run_id": "run-t1", "act": "end", "status": "success"}, ensure_ascii=False) + "\n"
            + json.dumps({"seq": 3, "run_id": "run-t2", "act": "user", "text": "edit calc"}, ensure_ascii=False) + "\n"
            + json.dumps({"seq": 4, "run_id": "run-t2", "act": "tool", "tool": "edit_file",
                          "kind": "edit", "args": {"path": "calc.py"}, "state": "completed", "ok": True}) + "\n",
            encoding="utf-8",
        )

        # Rewind Turn 2 -> calc.py restored, Turn 1's 5 imported files remain and must NOT leak into filesChanged/added
        code, body = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, body)
        self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), orig_calc)
        lds = W.registry()["threads"][cid]["lastDiffSummary"]
        self.assertEqual(lds["filesChanged"], 0)
        self.assertEqual(lds["added"], 0)
        self.assertEqual(lds["removed"], 0)
        self.assertEqual(lds["importedCount"], 5)
        self.assertTrue(all(f["status"] == "imported" and f["added"] == 0 for f in lds["files"]))

    def test_change_ranges_workspace_scope_and_targets_only_imported_materialize(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/ws-scope-imp"])
        cid = self.t["id"]

        # 1) targets_only=True with ONLY imported files (as produced by project_shell.WorkspaceChanges)
        op_sh = dict(
            id=uuid.uuid4().hex,
            operation="write",
            source=dict(actionId="act-sh-only", runId="run-sh-only"),
            target=dict(relative_paths=["a_shell_imp.py"]),
        )
        cid_sh = H.prepare(cid, self.r, self.ws, op_sh, targets_only=True)
        raw_sh = "".join(f"sh_{n} = {n}\n" for n in range(100)).encode("utf-8")
        (repo / "a_shell_imp.py").write_bytes(raw_sh)
        H.finish(
            cid, cid_sh, self.ws,
            verified=[dict(path="a_shell_imp.py", before=None, after=W.digest(raw_sh))],
            imported_paths={"a_shell_imp.py"},
        )
        frame_sh = R.materialize(cid, self.r["id"], "run", "run-sh-only")
        self.assertEqual(len(frame_sh["files"]), 1)
        self.assertEqual(frame_sh["files"][0]["status"], "imported")
        self.assertEqual(frame_sh["files"][0]["attribution"], "imported_existing_file")
        rs_sh = R.run_summary(cid, "run-sh-only", 0)
        self.assertEqual(rs_sh["totals"], {"additions": 0, "deletions": 0, "uncounted": 0, "imported": 1})

        # 2) workspace() scope classifies untouched imported files as imported (0 additions) and genuine edits first
        before = WD.snapshot_workspace_files(repo)
        for idx in range(4):
            fp = repo / f"a_ws_legacy_{idx}.py"
            fp.write_text("".join(f"w_{n} = {n}\n" for n in range(100)), encoding="utf-8")
            _set_old_mtime(fp, 7200.0)
        (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n# extra\n", encoding="utf-8")
        after = WD.snapshot_workspace_files(repo)
        td = WD.diff_workspace_snapshots(before, after, repo)
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-ws-2", action_id="act-ws-2", engine="agy",
            files_diff=td["changes"],
        )
        ws_frame = R.workspace(cid, self.r["id"])
        ws_detail = R.detail(cid, ws_frame["id"])
        self.assertEqual(ws_detail["totals"]["imported"], 5)
        self.assertLess(ws_detail["totals"]["additions"], 10)
        self.assertEqual(ws_detail["files"][0]["path"], "calc.py")
        self.assertEqual(ws_detail["files"][0]["status"], "modified")
        self.assertTrue(all(f["status"] == "imported" and f["additions"] == 0 for f in ws_detail["files"][1:]))

    def test_windows_case_insensitive_imported_path_clear(self):
        repo = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/win-case-imp"])
        cid = self.t["id"]
        sub = repo / "SubDir"
        sub.mkdir()
        fp = sub / "Legacy.py"
        fp.write_text("x = 1\n", encoding="utf-8")
        _set_old_mtime(fp, 7200.0)

        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-case-1", action_id="act-case-1", engine="agy",
            files_diff=[{
                "path": "SubDir/Legacy.py",
                "status": "imported",
                "attribution": "imported_existing_file",
                "imported": True,
                "beforeBytes": None,
                "afterBytes": b"x = 1\n",
            }],
        )
        H.record_external_cli_changes(
            cid, self.r, self.ws,
            run_id="run-case-2", action_id="act-case-2", engine="agy",
            files_diff=[{
                "path": "subdir/legacy.py",
                "status": "modified",
                "beforeBytes": b"x = 1\n",
                "afterBytes": b"x = 2\n",
            }],
        )
        with patch.object(H.os, "name", "nt"):
            self.assertEqual(H.imported_paths_for_conversation(cid, str(repo)), set())


if __name__ == "__main__":
    unittest.main()
