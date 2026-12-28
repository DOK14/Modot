"""Route-level regressions from the independent rewind review. All writes use temporary workspaces."""

import errno
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from loop import change_history as H, turn_rewind as TR, workbench as W
from loop.engines import workspace_diff as WD
from tools.test_p0_rewind_recovery import RewindRecoveryTestBase, _init_git_repo, _run_git, _write_events
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


class ReviewRewindTests(RewindRecoveryTestBase):
    def setUp(self):
        super().setUp()
        self.cid, self.run_dir = self._create_thread("A")
        self.work = self.root / "checkout"
        self.work.mkdir()
        self.resource, self.ws = self._bind_folder(self.cid, self.work, "res-a")
        self.x = self.work / "x.txt"
        self.x.write_bytes(b"0000")
        self.events = self.run_dir / "events.jsonl"
        self.rows = [{"run_id": "prev", "act": "user", "text": "first"},
                     {"run_id": "prev", "act": "end", "status": "success"}]
        _write_events(self.events, self.rows)
        self.checkpoint()

    def checkpoint(self, *roots):
        TR.capture_turn_checkpoint(self.run_dir, "run-a", list(roots) or [self.work], conversation_id=self.cid)

    def log(self, *tools, crew="l0", ended=True):
        rows = [{"act": "run_config", "crew": crew}, {"act": "user", "text": "second"}]
        rows += [{"act": "tool", "ok": True, "state": "completed", **tool} for tool in tools]
        if ended:
            rows.append({"act": "end", "status": "success"})
        _write_events(self.events, self.rows + [dict(row, run_id="run-a") for row in rows])

    def write(self, data, ident="a", path=None):
        target = path or self.x
        self._record_verified_write(self.cid, self.resource, self.ws, "run-a", ident, target.name,
                                    target.read_bytes() if target.exists() else None, data)
        self.log({"tool": "write_project_file", "args": {"relative_path": target.name}})

    def rewind(self):
        code, result = self.call("POST", f"/{self.cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, result)
        self.rewind_id = result["rewindId"]
        self.bk = TR._backups_dir(self.run_dir) / self.rewind_id
        return result["fileRollback"]

    def undo(self, expected=200):
        code, result = self.call("POST", f"/{self.cid}/rewind/undo", {"rewindId": self.rewind_id})
        self.assertEqual(code, expected, result)
        return result

    def git_checkpoint(self, *, tracked=True):
        _init_git_repo(self.work)
        if tracked:
            _run_git(self.work, "add", "x.txt")
        _run_git(self.work, "commit", "--allow-empty", "-m", "baseline")
        self.checkpoint()

    def git_case_rename(self, *, tracked=True, via_cli=False, staged=True, absolute=False, body=b"0000"):
        self.git_checkpoint(tracked=tracked)
        before = WD.snapshot_workspace_files(self.work) if via_cli else None
        upper = self.work / "X.txt"
        if tracked and staged:
            _run_git(self.work, "mv", "x.txt", "X.txt")
        else:
            self.x.rename(upper)
        if body != b"0000":
            upper.write_bytes(body)
        tool = {"tool": "rename_file", "args": {"old_path": str(self.x) if absolute else "x.txt",
                                                "new_path": str(upper) if absolute else "X.txt"}}
        if via_cli:
            delta = WD.diff_workspace_snapshots(before, WD.snapshot_workspace_files(self.work), self.work)
            H.record_external_cli_changes(self.cid, self.resource, self.ws, run_id="run-a", action_id="mv",
                                          engine="codex", files_diff=delta["changes"])
            self.log(tool, crew="cli")
        else:
            self.log(dict(tool, afterSha256=W.digest(body)))
        return upper

    def check_git_rename(self, *, body=b"0000", **options):
        upper = self.git_case_rename(body=body, **options)
        index = self.work / ".git" / "index"
        staged = index.read_bytes() if index.exists() else None
        alias = self.x.exists()
        rb = self.rewind()
        self.assertEqual(rb["status"], "rolled_back", rb)
        if alias:
            self.assertEqual(rb["removed"], [])
        self.assertIn("x.txt", os.listdir(self.work))
        self.assertNotIn("X.txt", os.listdir(self.work))
        self.assertEqual(self.x.read_bytes(), b"0000")
        self.undo()
        self.assertIn("X.txt", os.listdir(self.work))
        self.assertNotIn("x.txt", os.listdir(self.work))
        self.assertEqual(upper.read_bytes(), body)
        self.assertEqual(index.read_bytes() if index.exists() else None, staged)

    def test_git_case_rename_tracked(self):
        self.check_git_rename()

    def test_git_case_rename_absolute_tool_paths(self):
        self.check_git_rename(absolute=True)

    def test_git_case_rename_clean_status(self):
        self.check_git_rename(staged=False)

    def test_git_case_rename_cli_snapshot(self):
        self.check_git_rename(via_cli=True)

    def test_git_case_rename_transient_directory_error(self):
        aliases = TR._case_aliases

        def inspect(*args, **kwargs):
            with patch.object(os, "listdir", side_effect=PermissionError("temporary")):
                return aliases(*args, **kwargs)

        with patch.object(TR, "_case_aliases", inspect):
            self.check_git_rename(body=b"1111")

    def test_git_case_rename_atomic_write_failure_keeps_edited_file(self):
        upper = self.git_case_rename(body=b"1111", via_cli=True)
        if not self.x.exists():
            self.skipTest("requires case-insensitive rename")
        replace = os.replace

        def no_space(src, dst, *args, **kwargs):
            if Path(dst).name == "x.txt":
                raise OSError(errno.ENOSPC, "disk full")
            return replace(src, dst, *args, **kwargs)

        with patch.object(os, "replace", no_space):
            rb = self.rewind()
        self.assertEqual((rb["status"], rb["removed"]), ("partial", []))
        self.assertIn("X.txt", os.listdir(self.work))
        self.assertEqual(upper.read_bytes(), b"1111")
        self.undo()
        self.assertEqual(upper.read_bytes(), b"1111")

    def test_git_case_rename_and_edit(self):
        self.check_git_rename(body=b"1111")

    def test_git_case_rename_preexisting_untracked(self):
        self.check_git_rename(tracked=False)

    def test_git_case_rename_respects_external_save(self):
        upper = self.git_case_rename(body=b"1111", via_cli=True)
        upper.write_bytes(b"2222")
        self.assertEqual(self.rewind()["status"], "partial")
        self.assertEqual(upper.read_bytes(), b"2222")
        self.assertIn("X.txt", os.listdir(self.work))
        self.undo()
        self.assertEqual(upper.read_bytes(), b"2222")

    def test_git_case_sensitive_independent_files(self):
        upper = self.work / "X.txt"
        if upper.exists():
            self.skipTest("case-sensitive volume required")
        upper.write_bytes(b"BBBB")
        self.git_checkpoint()
        self.write(b"AAAA")
        upper.write_bytes(b"EDIT")
        self.rewind()
        self.assertEqual((self.x.read_bytes(), upper.read_bytes()), (b"0000", b"EDIT"))
        self.undo()
        self.assertEqual((self.x.read_bytes(), upper.read_bytes()), (b"AAAA", b"EDIT"))

    def test_nested_case_undo_missing_parent_is_retryable(self):
        sub = self.work / "sub"
        sub.mkdir()
        lower = self.x.rename(sub / "x.txt")
        self.checkpoint()
        upper = lower.rename(sub / "X.txt")
        self.log({"tool": "rename_file", "args": {"old_path": "sub/x.txt", "new_path": "sub/X.txt"},
                  "afterSha256": W.digest(b"0000")})
        full = self.events.read_bytes()
        self.assertEqual(self.rewind()["status"], "rolled_back")
        prefix = self.events.read_bytes()
        lower.unlink()
        sub.rmdir()
        conflict = self.undo(409)
        self.assertEqual(conflict["code"], "rewind_undo_file_conflict")
        self.assertTrue(conflict["retryable"])
        self.assertEqual(self.events.read_bytes(), prefix)
        sub.mkdir()
        lower.write_bytes(b"0000")
        self.undo()
        self.assertEqual(self.events.read_bytes(), full)
        self.assertIn("X.txt", os.listdir(sub))
        self.assertEqual(upper.read_bytes(), b"0000")

    def test_verified_write_back_to_checkpoint_preserves_previous_writer(self):
        self.check_previous_writer()

    def test_git_verified_write_back_to_clean_head_preserves_previous_writer(self):
        self.git_checkpoint()
        self.check_previous_writer()

    def check_previous_writer(self):
        cid, _ = self._create_thread("B")
        res, ws = self._bind_folder(cid, self.work, "res-b")
        self._record_verified_write(cid, res, ws, "run-b", "b1", "x.txt", b"0000", b"BBBB")
        self.write(b"0000")
        self.assertEqual(self.rewind()["status"], "rolled_back")
        self.assertEqual(self.x.read_bytes(), b"BBBB")
        self.undo()
        self.assertEqual(self.x.read_bytes(), b"0000")

    def test_case_rename_round_trip_or_explicit_preservation(self):
        upper = self.work / "X.txt"
        self.x.rename(upper)
        self.log({"tool": "rename_file", "args": {"old_path": "x.txt", "new_path": "X.txt"},
                  "afterSha256": W.digest(b"0000")})
        rb = self.rewind()
        if rb["status"] == "partial":
            self.assertTrue(rb["conflicts"])
            self.assertEqual(upper.read_bytes(), b"0000")
            self.assertIn("X.txt", os.listdir(self.work))
        else:
            self.assertEqual(self.x.read_bytes(), b"0000")
            self.assertIn("x.txt", os.listdir(self.work))
        self.undo()
        self.assertEqual(upper.read_bytes(), b"0000")
        self.assertIn("X.txt", os.listdir(self.work))

    def test_distinct_case_sensitive_files_are_not_aliases(self):
        upper = self.work / "X.txt"
        if upper.exists():
            self.skipTest("case-sensitive volume required")
        upper.write_bytes(b"1111")
        self.checkpoint()
        self.write(b"aaaa")
        upper.write_bytes(b"manual")
        self.rewind()
        self.assertEqual(upper.read_bytes(), b"manual")
        self.assertEqual(self.x.read_bytes(), b"0000")

    def test_previous_writer_is_preserved_across_interleaved_edits(self):
        cid, _ = self._create_thread("B")
        res, ws = self._bind_folder(cid, self.work, "res-b")
        self._record_verified_write(cid, res, ws, "run-b", "b1", "x.txt", b"0000", b"BBBB")
        self.write(b"BBBA", "a1")
        self.write(b"BBAA", "a2")
        self.rewind()
        self.assertEqual(self.x.read_bytes(), b"BBBB")
        self.undo()
        self.assertEqual(self.x.read_bytes(), b"BBAA")
        self._record_verified_write(cid, res, ws, "run-b", "b2", "x.txt", b"BBAA", b"CCCC")
        self.write(b"CCCA", "a3")
        self.rewind()
        self.assertEqual(self.x.read_bytes(), b"CCCC")

    def test_interrupted_round_with_no_evidence(self):
        self.x.write_bytes(b"user")
        self.log(ended=False)
        self.assertIn("x.txt", self.rewind()["skipped"])
        self.assertEqual(self.x.read_bytes(), b"user")

    def test_cli_without_version(self):
        self.x.write_bytes(b"user")
        self.log({"tool": "edit_file", "args": {"file_path": "x.txt"}}, crew="cli")
        self.assertIn("x.txt", self.rewind()["skipped"])
        self.assertEqual(self.x.read_bytes(), b"user")

    def test_cli_large_hash_is_checked(self):
        before = WD.snapshot_workspace_files(self.work)
        self.x.write_bytes(b"A" * (5 * 1024 * 1024))
        delta = WD.diff_workspace_snapshots(before, WD.snapshot_workspace_files(self.work), self.work)
        row = H.record_external_cli_changes(self.cid, self.resource, self.ws, run_id="run-a",
                                          action_id="edit", engine="codex", files_diff=delta["changes"])
        self.assertTrue(row["files"][0]["after"]["hash"])
        self.log({"tool": "edit_file", "args": {"file_path": "x.txt"}}, crew="cli")
        self.x.write_bytes(b"M" * self.x.stat().st_size)
        self.assertIn("x.txt", self.rewind()["skipped"])
        self.assertEqual(self.x.read_bytes(), b"M" * (5 * 1024 * 1024))

    def test_root_scoped_tool_cannot_claim_second_resource(self):
        alt = self.root / "other"
        alt.mkdir()
        other = alt / "x.txt"
        other.write_bytes(b"old")
        self.checkpoint(self.work, alt)
        self.write(b"AAAA")
        other.write_bytes(b"AAAA")
        self.log({"tool": "write_project_file", "args": {"relative_path": "x.txt", "resource_id": "res-a"},
                  "afterSha256": W.digest(b"AAAA")})
        self.rewind()
        self.assertEqual(self.x.read_bytes(), b"0000")
        self.assertEqual(other.read_bytes(), b"AAAA")

    def test_save_after_approval_before_backup(self):
        self.write(b"AAAA")
        original = TR._backup_disk_before_mutate

        def save(*args, **kwargs):
            self.x.write_bytes(b"MMMM")
            return original(*args, **kwargs)

        with patch.object(TR, "_backup_disk_before_mutate", save):
            self.assertIn("x.txt", self.rewind()["skipped"])
        self.assertEqual(self.x.read_bytes(), b"MMMM")
        self.undo()
        self.assertEqual(self.x.read_bytes(), b"MMMM")

    def test_save_after_replace_is_not_undo_baseline(self):
        self.write(b"AAAA")
        original = os.replace

        def save(src, dst, *args, **kwargs):
            original(src, dst, *args, **kwargs)
            if Path(dst).name == "x.txt":
                self.x.write_bytes(b"MMMM")

        with patch.object(os, "replace", save):
            self.rewind()
        self.assertEqual(self.undo(409)["code"], "rewind_undo_file_conflict")
        self.assertEqual(self.x.read_bytes(), b"MMMM")

    def test_missing_or_corrupt_log_does_not_destroy_prefix(self):
        self.write(b"AAAA")
        full = self.events.read_bytes()
        self.rewind()
        prefix = self.events.read_bytes()
        self.assertEqual(len(prefix.splitlines()), 2)
        backup = self.bk / "events.jsonl"
        backup.unlink()
        self.assertEqual(self.undo(409)["code"], "rewind_undo_backup_missing")
        backup.write_bytes(full[:-1] + b"?")
        self.assertEqual(self.undo(409)["code"], "rewind_undo_backup_missing")
        self.assertEqual(self.events.read_bytes(), prefix)
        self.assertEqual(self.x.read_bytes(), b"0000")
        backup.write_bytes(full)
        self.undo()
        self.assertEqual(self.events.read_bytes(), full)
        self.assertEqual(self.x.read_bytes(), b"AAAA")

    def test_cut_before_commit_record(self):
        self.write(b"AAAA")
        full = self.events.read_bytes()
        self.rewind_id = "1234abcd1234abcd"
        original = TR.atomic_json

        def crash(path, record, *args, **kwargs):
            if path.name == "manifest.json" and record.get("status") == "events_committed":
                self.assertEqual(record["rewindId"], self.rewind_id)
                raise SystemExit("abrupt stop")
            return original(path, record, *args, **kwargs)

        with patch.object(TR, "atomic_json", crash), self.assertRaises(SystemExit):
            self.call("POST", f"/{self.cid}/rewind", {"restoreFiles": True, "rewindId": self.rewind_id})
        self.assertEqual(len(self.events.read_bytes().splitlines()), 2)
        self.undo()
        self.assertEqual(self.events.read_bytes(), full)
        self.assertEqual(self.x.read_bytes(), b"AAAA")

    def test_preselected_id_validation_and_duplicate_are_side_effect_free(self):
        self.write(b"AAAA")
        full = self.events.read_bytes()
        url = f"/{self.cid}/rewind"
        for invalid in ("", "ABCD1234ABCD1234", "../overlap", None, 123):
            code, body = self.call("POST", url, {"rewindId": invalid})
            self.assertEqual((code, body["code"]), (400, "invalid_arguments"))
        self.assertEqual(self.events.read_bytes(), full)
        self.rewind_id = "1234567890abcdef"
        args = {"restoreFiles": True, "rewindId": self.rewind_id}
        code, body = self.call("POST", url, args)
        self.assertEqual((code, body["rewindId"]), (200, self.rewind_id))
        saved = self.events.read_bytes()
        bk = TR._backups_dir(self.run_dir) / self.rewind_id
        manifest = (bk / "manifest.json").read_bytes()
        other = "1234567890abcdee"
        (bk.parent / other).mkdir()
        with patch.object(TR, "_is_run_active", side_effect=AssertionError("duplicate reached stop")):
            for key in (self.rewind_id, other):
                code, body = self.call("POST", url, dict(args, rewindId=key))
                self.assertEqual((code, body["code"]), (409, "rewind_id_conflict"))
        self.assertTrue((bk.parent / other).is_dir())
        self.assertEqual(self.events.read_bytes(), saved)
        self.assertEqual(manifest, (bk / "manifest.json").read_bytes())
        self.undo()
        self.assertEqual(self.events.read_bytes(), full)

    def test_undo_enospc_only_retries_unfinished_paths(self):
        self.write(b"AAAA")
        y = self.work / "y.txt"
        self.write(b"YYYY", "a-y", y)
        self.rewind()
        original = TR._atomic_write_from_blob

        def no_space(run_dir, digest, dst, **kwargs):
            if dst.name == "y.txt":
                raise OSError(errno.ENOSPC, "disk full")
            return original(run_dir, digest, dst, **kwargs)

        with patch.object(TR, "_atomic_write_from_blob", no_space):
            first = self.undo()
        self.assertTrue(first["partial"])
        self.assertTrue(first["retryable"])
        self.assertEqual(self.x.read_bytes(), b"AAAA")
        self.x.write_bytes(b"MMMM")
        with patch.object(TR, "_write_events_bytes_safe", side_effect=AssertionError("replayed log")):
            again = self.undo()
        self.assertEqual(again["restoredFiles"], ["y.txt"])
        self.assertEqual(self.x.read_bytes(), b"MMMM")
        self.assertEqual(y.read_bytes(), b"YYYY")
        self.assertEqual(self.undo(409)["code"], "rewind_undo_expired")


class RealWriteReviewTests(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def test_project_service_undo_uses_native_receipt_not_test_injected_hash(self):
        from loop import code_service
        from loop.tools import reset_call, set_call

        root = self.setup_code()
        W.safe_git(self.ws, ["switch", "-c", "agent/rewind"])
        cid, rid = self.t["id"], "a" * 32
        run = self.root / cid
        target = root / "calc.py"
        TR.capture_turn_checkpoint(run, rid, TR.resolve_turn_workspaces(run, root, self.t), conversation_id=cid)
        # External edit after the checkpoint, before the native tool read.
        prior = b"# manual\r\ndef add(a,b):\r\n    return a-b\r\n"
        target.write_bytes(prior)
        token = set_call(dict(sessionId=cid, runId=rid, actionId="b" * 32, role="executor"))
        try:
            result = code_service.invoke(self.execution_root, "edit", self.r["id"], relative_path="calc.py",
                                         expected_revision=W.digest(prior), old_text="return a-b", new_text="return a+b")
        finally:
            reset_call(token)
        self.assertTrue(result["ok"], result)
        edited = target.read_bytes()
        self.assertIn(b"return a+b", edited)
        _write_events(run / "events.jsonl", [{"act": "user", "run_id": rid, "text": "edit"},
                                            {"act": "end", "run_id": rid, "status": "success"}])
        status, response = self.call("POST", f"/{cid}/rewind", {"restoreFiles": True})
        self.assertEqual(status, 200, response)
        self.assertEqual(target.read_bytes(), prior, response)
        status, body = self.call("POST", f"/{cid}/rewind/undo", {"rewindId": response["rewindId"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(target.read_bytes(), edited)
