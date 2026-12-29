#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch 14 M0 regression tests covering M0-5, M0-6, and M0-8.

  - M0-5: Git same-turn create + case-only rename (`n.txt` -> `N.txt`) rewind
          returns `status="rolled_back"` with 0 warnings, preserves external
          post-turn edits, restores exact spelling on undo, and keeps
          case-sensitive POSIX semantics intact.
  - M0-6: No-ID engine emitting two distinct stop-notice strings sequentially
          (e.g. assistant `"已中断"` then turn_result `"任务已取消"`) preserves
          already streamed report text on `stopped=True` while keeping normal
          `stopped=False` resolution intact.
  - M0-8: WorkBuddy and Claude warm-pool fingerprints include `mcp_endpoint`
          (matching AGY) so changing `mcp_endpoint` invalidates warm reuse.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import change_history as H  # noqa: E402
from loop import cli_engines as CE  # noqa: E402
from loop import cli_warm_pool as CWP  # noqa: E402
from loop import turn_rewind as TR  # noqa: E402
from loop import workbench as W  # noqa: E402
from loop.engines import workspace_diff as WD  # noqa: E402
from loop.engines.common import CliEngineAdapter, ir_message  # noqa: E402
from tools.test_p0_rewind_recovery import (  # noqa: E402
    RewindRecoveryTestBase,
    _init_git_repo,
    _run_git,
    _write_events,
)


def _make_py_shim(root: Path, name: str, script_body: str) -> Path:
    py_file = root / f"{name}.py"
    py_file.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        shim = root / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_file}" %*\r\n', encoding="utf-8")
        return shim
    shim = root / f"{name}.sh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py_file}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


# ═══════════════════════════════════════════════════════════════════════════
# M0-5: Git same-turn create + case-only rename rewind
# ═══════════════════════════════════════════════════════════════════════════


class TestM05GitSameTurnCreateCaseRename(RewindRecoveryTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.cid, self.run_dir = self._create_thread("M0-5")
        self.work = self.root / "repo"
        self.work.mkdir()
        self.resource, self.ws = self._bind_folder(self.cid, self.work, "res-m05")
        (self.work / "seed.txt").write_bytes(b"seed")
        _init_git_repo(self.work)
        _run_git(self.work, "add", "seed.txt")
        _run_git(self.work, "commit", "-m", "init")
        self.events = self.run_dir / "events.jsonl"
        self.base_rows = [
            {"run_id": "prev", "act": "user", "text": "first"},
            {"run_id": "prev", "act": "end", "status": "success"},
        ]
        _write_events(self.events, self.base_rows)
        TR.capture_turn_checkpoint(self.run_dir, "run-a", [self.work], conversation_id=self.cid)

    def _log_turn(self, *tools: dict, crew: str = "l0") -> None:
        rows = [{"act": "run_config", "crew": crew}, {"act": "user", "text": "create and rename"}]
        rows += [{"act": "tool", "ok": True, "state": "completed", **tool} for tool in tools]
        rows.append({"act": "end", "status": "success"})
        _write_events(self.events, self.base_rows + [dict(r, run_id="run-a") for r in rows])

    def _rewind(self) -> tuple[str, dict]:
        code, res = self.call("POST", f"/{self.cid}/rewind", {"restoreFiles": True})
        self.assertEqual(code, 200, res)
        return res["rewindId"], res["fileRollback"]

    def _undo(self, rewind_id: str, expected: int = 200) -> dict:
        code, res = self.call("POST", f"/{self.cid}/rewind/undo", {"rewindId": rewind_id})
        self.assertEqual(code, expected, res)
        return res

    def test_git_same_turn_create_and_case_rename_native_and_cli(self) -> None:
        for via_cli in (False, True):
            with self.subTest(via_cli=via_cli):
                self.tearDown()
                self.setUp()
                before = WD.snapshot_workspace_files(self.work) if via_cli else None
                lower = self.work / "n.txt"
                upper = self.work / "N.txt"
                body = b"fresh-payload"
                if via_cli:
                    lower.write_bytes(body)
                    os.rename(lower, upper)
                    delta = WD.diff_workspace_snapshots(before, WD.snapshot_workspace_files(self.work), self.work)
                    H.record_external_cli_changes(
                        self.cid,
                        self.resource,
                        self.ws,
                        run_id="run-a",
                        action_id="cli-1",
                        engine="codex",
                        files_diff=delta["changes"],
                    )
                    self._log_turn(
                        {"tool": "write_project_file", "args": {"relative_path": "n.txt"}},
                        {"tool": "rename_file", "args": {"old_path": "n.txt", "new_path": "N.txt"}},
                        crew="cli",
                    )
                else:
                    self._record_verified_write(self.cid, self.resource, self.ws, "run-a", "w1", "n.txt", None, body)
                    os.rename(lower, upper)
                    self._log_turn(
                        {"tool": "write_project_file", "args": {"relative_path": "n.txt"}, "afterSha256": W.digest(body)},
                        {"tool": "rename_file", "args": {"old_path": "n.txt", "new_path": "N.txt"}, "afterSha256": W.digest(body)},
                    )

                rewind_id, rb = self._rewind()
                self.assertEqual(rb["status"], "rolled_back", rb)
                self.assertEqual(rb["warnings"], [], rb)
                self.assertEqual(rb.get("conflicts") or [], [], rb)
                self.assertEqual(rb["removed"], ["N.txt"], rb)
                self.assertNotIn("n.txt", os.listdir(self.work))
                self.assertNotIn("N.txt", os.listdir(self.work))

                self._undo(rewind_id)
                self.assertIn("N.txt", os.listdir(self.work))
                self.assertNotIn("n.txt", os.listdir(self.work))
                self.assertEqual(upper.read_bytes(), body)

    def test_git_same_turn_staged_create_and_case_rename(self) -> None:
        lower = self.work / "n.txt"
        upper = self.work / "N.txt"
        body = b"staged-fresh"
        self._record_verified_write(self.cid, self.resource, self.ws, "run-a", "w1", "n.txt", None, body)
        _run_git(self.work, "add", "n.txt")
        os.rename(lower, upper)
        self._log_turn(
            {"tool": "write_project_file", "args": {"relative_path": "n.txt"}, "afterSha256": W.digest(body)},
            {"tool": "rename_file", "args": {"old_path": "n.txt", "new_path": "N.txt"}, "afterSha256": W.digest(body)},
        )

        rewind_id, rb = self._rewind()
        self.assertEqual(rb["status"], "rolled_back", rb)
        self.assertEqual(rb["warnings"], [], rb)
        self.assertEqual(rb.get("conflicts") or [], [], rb)
        self.assertEqual(rb["removed"], ["N.txt"], rb)
        self.assertNotIn("n.txt", os.listdir(self.work))
        self.assertNotIn("N.txt", os.listdir(self.work))

        self._undo(rewind_id)
        self.assertIn("N.txt", os.listdir(self.work))
        self.assertEqual(upper.read_bytes(), body)

    def test_git_same_turn_nested_create_and_case_rename(self) -> None:
        sub = self.work / "sub"
        sub.mkdir()
        lower = sub / "n.txt"
        upper = sub / "N.txt"
        body = b"nested-fresh"
        self._record_verified_write(self.cid, self.resource, self.ws, "run-a", "w1", "sub/n.txt", None, body)
        os.rename(lower, upper)
        self._log_turn(
            {"tool": "write_project_file", "args": {"relative_path": "sub/n.txt"}, "afterSha256": W.digest(body)},
            {"tool": "rename_file", "args": {"old_path": "sub/n.txt", "new_path": "sub/N.txt"}, "afterSha256": W.digest(body)},
        )

        rewind_id, rb = self._rewind()
        self.assertEqual(rb["status"], "rolled_back", rb)
        self.assertEqual(rb["warnings"], [], rb)
        self.assertEqual(rb["removed"], ["sub/N.txt"], rb)
        self.assertFalse(sub.exists())

        self._undo(rewind_id)
        self.assertIn("N.txt", os.listdir(sub))
        self.assertEqual(upper.read_bytes(), body)

    def test_git_same_turn_create_case_rename_preserves_external_edit(self) -> None:
        lower = self.work / "n.txt"
        upper = self.work / "N.txt"
        body = b"turn-body"
        self._record_verified_write(self.cid, self.resource, self.ws, "run-a", "w1", "n.txt", None, body)
        os.rename(lower, upper)
        self._log_turn(
            {"tool": "write_project_file", "args": {"relative_path": "n.txt"}, "afterSha256": W.digest(body)},
            {"tool": "rename_file", "args": {"old_path": "n.txt", "new_path": "N.txt"}, "afterSha256": W.digest(body)},
        )
        # External post-turn edit must NEVER be deleted or overwritten
        upper.write_bytes(b"external-save")

        _, rb = self._rewind()
        self.assertEqual(rb["status"], "partial", rb)
        self.assertEqual(rb["removed"], [], rb)
        self.assertEqual(len(rb.get("conflicts") or []), 1, rb)
        self.assertIn("N.txt", os.listdir(self.work))
        self.assertEqual(upper.read_bytes(), b"external-save")

    def test_case_sensitive_distinct_or_hardlink_entries_are_never_collapsed(self) -> None:
        # Distinct inodes (samefile=False) must never be merged
        with mock.patch.object(os.path, "samefile", return_value=False):
            self.assertFalse(TR._same_volume_case_alias(self.work, "n.txt", "N.txt"))
            self.assertEqual(TR._drop_duplicate_new_case_aliases(self.work, [["n.txt", "N.txt"]]), set())

        # Two hard links on a case-sensitive volume (samefile=True AND both names in listdir) must never be merged
        (self.work / "N.txt").write_bytes(b"link")
        with mock.patch.object(os.path, "samefile", return_value=True), \
             mock.patch.object(os, "listdir", return_value=["seed.txt", "n.txt", "N.txt"]):
            self.assertFalse(TR._same_volume_case_alias(self.work, "n.txt", "N.txt"))
            self.assertEqual(TR._drop_duplicate_new_case_aliases(self.work, [["n.txt", "N.txt"]]), set())


# ═══════════════════════════════════════════════════════════════════════════
# M0-6: Two distinct stop-notice strings on no-ID engine
# ═══════════════════════════════════════════════════════════════════════════


class TestM06NoIdSequentialStopNotices(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-m0-6-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_legacy_state(self) -> CE._CliTurnState:
        class _LegacyAdapter(CliEngineAdapter):
            engine_id = "legacy_mock"

            def parse_line(self, raw_line: str):
                return [json.loads(raw_line)]

        return CE._CliTurnState(
            engine_id="legacy_mock",
            adapter=_LegacyAdapter(),
            eff_model="test",
            resume_session_id="",
            started_at=0.0,
        )

    def test_two_distinct_stop_notices_preserve_streamed_report(self) -> None:
        report = "这是已经流式输出的完整阶段分析报告。" * 40
        for with_step in (False, True):
            with self.subTest(with_step=with_step):
                st = self._make_legacy_state()
                events = [ir_message(report, delta=True)]
                if with_step:
                    events.append({"type": "step", "tool": "inspect_code"})
                events.extend([
                    ir_message("已中断", delta=False, mode="final", completed=True, stage="assistant"),
                    ir_message("任务已取消", delta=False, mode="final", completed=True, stage="turn_result"),
                ])
                for ev in events:
                    st.consume_line(json.dumps(ev, ensure_ascii=False))

                resolved_stopped = CE._resolve_cli_text_output(
                    st.final_message,
                    st.message_chunks,
                    st.chunks_after_final,
                    stopped=True,
                    segments=st.message_segments,
                )
                self.assertEqual(resolved_stopped, report)

                exported_stopped = st.export_messages(stopped=True)
                self.assertEqual(exported_stopped[0]["text"], report)
                self.assertFalse(exported_stopped[0]["completed"])

                # Normal (non-stopped) completion still selects the final turn_result
                resolved_normal = CE._resolve_cli_text_output(
                    st.final_message,
                    st.message_chunks,
                    st.chunks_after_final,
                    stopped=False,
                    segments=st.message_segments,
                )
                self.assertEqual(resolved_normal, "任务已取消")

    def test_two_distinct_stop_notices_after_prior_completed_message(self) -> None:
        first_msg = "第一段已完成回复。"
        report = "第二段正在输出的详细报告。" * 20
        st = self._make_legacy_state()
        for ev in (
            ir_message(first_msg, delta=False, mode="final", completed=True, stage="assistant"),
            ir_message(report, delta=True),
            ir_message("已中断", delta=False, mode="final", completed=True, stage="assistant"),
            ir_message("任务已取消", delta=False, mode="final", completed=True, stage="turn_result"),
        ):
            st.consume_line(json.dumps(ev, ensure_ascii=False))

        resolved_stopped = CE._resolve_cli_text_output(
            st.final_message,
            st.message_chunks,
            st.chunks_after_final,
            stopped=True,
            segments=st.message_segments,
        )
        self.assertEqual(resolved_stopped, f"{first_msg}\n\n{CE._INCOMPLETE_REPLY_MARKER}\n{report}")

    def test_turn_result_extending_streamed_report_still_wins_on_stop(self) -> None:
        report = "报告正文开头"
        extended = report + "以及完整收尾。"
        st = self._make_legacy_state()
        for ev in (
            ir_message(report, delta=True),
            ir_message("已中断", delta=False, mode="final", completed=True, stage="assistant"),
            ir_message(extended, delta=False, mode="final", completed=True, stage="turn_result"),
        ):
            st.consume_line(json.dumps(ev, ensure_ascii=False))

        resolved_stopped = CE._resolve_cli_text_output(
            st.final_message,
            st.message_chunks,
            st.chunks_after_final,
            stopped=True,
            segments=st.message_segments,
        )
        self.assertEqual(resolved_stopped, extended)

    def test_end_to_end_workbuddy_no_id_assistant_then_distinct_result_on_stop(self) -> None:
        report = "长报告内容片段。" * 80
        rows = [
            {
                "type": "stream_event",
                "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": report}},
            },
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": "已中断"}]},
            },
            {
                "type": "result",
                "subtype": "success",
                "result": "任务已取消",
            },
        ]
        shim = _make_py_shim(
            self.tmp,
            "wb_two_stop_notices",
            "".join(f"print({json.dumps(r, ensure_ascii=False)!r}, flush=True)\n" for r in rows)
            + "import time; time.sleep(5)\n",
        )
        live: list[dict] = []
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
             mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}):
            res = CE.run_cli_turn(
                engine_id="workbuddy",
                prompt="two stop notices",
                cwd=self.work,
                conversation_id="conv-m06-wb",
                run_id="run-m06-wb",
                on_ir=live.append,
                timeout_sec=10.0,
                should_stop=lambda: any(e.get("stage") == "turn_result" for e in live),
            )
        self.assertTrue(res.get("stopped"), res)
        self.assertFalse(res.get("ok"), res)
        self.assertEqual(res.get("text"), report)
        msgs = res.get("messages") or []
        self.assertGreaterEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["text"], report)
        self.assertFalse(msgs[0]["completed"])


# ═══════════════════════════════════════════════════════════════════════════
# M0-8: WorkBuddy & Claude warm-pool fingerprint includes mcp_endpoint
# ═══════════════════════════════════════════════════════════════════════════


class TestM08WarmPoolMcpEndpointFingerprint(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-m0-8-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "workspace"
        self.work.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_pool_turn(
        self,
        pool: CWP.StreamJsonWarmPool,
        *,
        cid: str,
        run_id: str,
        exe: str,
        resume_sid: str,
        mcp_endpoint: str,
        mcp_groups: list[str],
    ) -> dict:
        warm_meta: dict = {}
        result_meta: dict = {}
        for ln in pool.run_turn_stream(
            conversation_id=cid,
            run_id=run_id,
            prompt="ping",
            cwd=str(self.work),
            exe=exe,
            model="",
            effort="",
            permission_mode="workspace",
            resume_session_id=resume_sid,
            mcp_endpoint=mcp_endpoint,
            mcp_groups=mcp_groups,
        ):
            obj = json.loads(ln)
            if obj.get("_modot_warm"):
                warm_meta = obj
            elif obj.get("type") == "result":
                result_meta = obj
        return {"warm": warm_meta, "result": result_meta}

    def test_workbuddy_and_claude_invalidate_warm_reuse_when_mcp_endpoint_changes(self) -> None:
        shim = _make_py_shim(
            self.tmp,
            "warm_mcp_probe",
            textwrap.dedent("""\
                import json, os, sys
                mcp_url = ""
                argv = sys.argv[1:]
                for i, tok in enumerate(argv):
                    if tok == "--mcp-config" and i + 1 < len(argv):
                        with open(argv[i + 1], "r", encoding="utf-8") as fh:
                            cfg = json.load(fh)
                        mcp_url = ((cfg.get("mcpServers") or {}).get("modot") or {}).get("env", {}).get("MODOT_MCP_URL", "")
                sid = "sid-shared-1"
                for raw in sys.stdin:
                    if not raw.strip():
                        continue
                    print(json.dumps({"type": "system", "session_id": sid}), flush=True)
                    print(json.dumps({
                        "type": "result",
                        "subtype": "success",
                        "session_id": sid,
                        "result": f"pid={os.getpid()}|mcp={mcp_url}",
                        "mcp_url": mcp_url,
                        "pid": os.getpid(),
                    }), flush=True)
            """),
        )

        ep1 = "http://127.0.0.1:19001/api/v2/cli-engines/mcp-call"
        ep2 = "http://127.0.0.1:19002/api/v2/cli-engines/mcp-call"

        for engine_id, spec in (("workbuddy", CWP.WORKBUDDY_WARM_SPEC), ("claude", CWP.CLAUDE_WARM_SPEC)):
            with self.subTest(engine=engine_id):
                pool = CWP.StreamJsonWarmPool(spec, ttl_sec=60.0, max_sessions=2, reap_interval_sec=60.0)
                try:
                    cid = f"conv-m08-{engine_id}"
                    # Turn 1: cold spawn with ep1
                    t1 = self._run_pool_turn(
                        pool, cid=cid, run_id="r1", exe=str(shim), resume_sid="",
                        mcp_endpoint=ep1, mcp_groups=["core"],
                    )
                    self.assertFalse(t1["warm"].get("warmHit"), t1)
                    self.assertEqual(t1["result"].get("mcp_url"), ep1)
                    pid1 = t1["warm"].get("pid")
                    self.assertTrue(pid1)

                    # Turn 2: identical mcp_endpoint -> warm reuse!
                    t2 = self._run_pool_turn(
                        pool, cid=cid, run_id="r2", exe=str(shim), resume_sid="sid-shared-1",
                        mcp_endpoint=ep1, mcp_groups=["core"],
                    )
                    self.assertTrue(t2["warm"].get("warmHit"), t2)
                    self.assertEqual(t2["warm"].get("pid"), pid1)
                    self.assertEqual(t2["result"].get("mcp_url"), ep1)

                    # Turn 3: changed mcp_endpoint -> MUST NOT reuse old warm process!
                    t3 = self._run_pool_turn(
                        pool, cid=cid, run_id="r3", exe=str(shim), resume_sid="sid-shared-1",
                        mcp_endpoint=ep2, mcp_groups=["core"],
                    )
                    self.assertFalse(t3["warm"].get("warmHit"), t3)
                    pid2 = t3["warm"].get("pid")
                    self.assertNotEqual(pid2, pid1)
                    self.assertEqual(t3["result"].get("mcp_url"), ep2)

                    # Turn 4: cleared mcp_endpoint -> MUST NOT reuse ep2 process!
                    t4 = self._run_pool_turn(
                        pool, cid=cid, run_id="r4", exe=str(shim), resume_sid="sid-shared-1",
                        mcp_endpoint="", mcp_groups=["core"],
                    )
                    self.assertFalse(t4["warm"].get("warmHit"), t4)
                    pid3 = t4["warm"].get("pid")
                    self.assertNotEqual(pid3, pid2)
                    self.assertEqual(t4["result"].get("mcp_url"), "")
                finally:
                    pool.shutdown_all()


if __name__ == "__main__":
    unittest.main()
