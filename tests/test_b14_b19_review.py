"""Offline regression probes for Batches 14–19."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from bin import server
from loop import cost, loop, permissions
from loop.desktop_cu import wait_monitor as trace
from loop.policy import Policy
from tests.test_m4_4_cost_budget import _ScriptedUsageProvider, _make_echo_registry


class ReviewTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_DATA": str(self.root),
            "HARNESS_PRICES": str(self.root / "prices.json"),
        }))

    def test_sensitive_step_omits_label_key_and_error_text(self):
        for field, value in (("label", "private-label"), ("key", "private-keypress")):
            row = trace.record_trace_step(
                self.root, step_kind="act", target_title="Bitwarden Vault", action="annotate",
                params={field: value}, result={"ok": False, "error": "private-window-error"})
            self.assertTrue(row["sensitive"])
            for payload in (row, trace.export_trace_to_cu_bench_case(self.root)):
                self.assertNotIn("private-", json.dumps(payload))

    def test_post_action_sensitive_page_excludes_pixels(self):
        row = trace.record_trace_step(
            self.root, step_kind="act", target_title="Home", action="click",
            result={"ok": True, "postObservation": {"title": "1Password - Personal Vault"}},
            image_bytes=b"\xff\xd8\xff\xe0" + bytes(200))
        self.assertTrue(row["sensitive"])
        self.assertFalse(row["hasThumbnail"])
        self.assertFalse((self.root / "desktop-trace" / "frames").exists())

    def test_single_step_obeys_byte_limit(self):
        with patch.dict(os.environ, {"HARNESS_DESKTOP_TRACE_MAX_BYTES": "1024"}):
            trace.record_trace_step(self.root, step_kind="act", action="type",
                                    params={"text": "界" * 390})
            self.assertLessEqual(trace.load_trace(self.root)["totalBytes"], 1024)

    def test_credential_in_ocr_blocks_thumbnail_and_export_ids_are_scrubbed(self):
        marker = "github_" + "pat_" + "dummy" * 6
        row = trace.record_trace_step(self.root, step_kind="observe", action="observe:window",
                                      result={"ok": True, "ocrText": "Access " + marker},
                                      image_bytes=b"\\xff" + bytes(200))
        exported = trace.export_trace_to_cu_bench_case(self.root, task_id=marker)
        self.assertNotIn(marker, json.dumps(exported))
        self.assertFalse(row["hasThumbnail"])
        self.assertFalse((self.root / "desktop-trace" / "frames").exists())

    def test_json_token_and_path_are_masked_in_saved_params(self):
        marker = "dummy-private-input"
        sample_path = "C:/" + "Us" + "ers/alice/Documents"
        row = trace.record_trace_step(self.root, step_kind="act", target_title=sample_path,
                                      action="type", params={"text": json.dumps({"token": marker})})
        for payload in (row, trace.export_trace_to_cu_bench_case(self.root)):
            self.assertNotIn(marker, json.dumps(payload))
            self.assertNotIn("alice", json.dumps(payload))

    def test_concurrent_trace_sequence(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(lambda i: trace.record_trace_step(
                self.root, step_kind="act", params={"x": i}), range(16)))
        self.assertEqual(sorted(r["seq"] for r in rows), list(range(1, 17)))
        self.assertEqual(trace.load_trace(self.root)["totalSteps"], 16)

    def test_bench_cli_with_repository_already_on_pythonpath(self):
        repo = Path(__file__).resolve().parents[1]
        run = subprocess.run(
            [sys.executable, "-B", str(repo / "bin" / "bench.py"), "--suite", "agent-continuous", "--mode", "mock"],
            cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)}, timeout=60,
            capture_output=True, text=True, encoding="utf8",
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("[agent-continuous] mode=mock", run.stdout)

    def test_stt_error_redacts_opaque_authorization(self):
        marker = "test-local-stt-marker"
        status, body = server._transcribe_via_local_cmd(
            b"test", ext=".wav", language="en", cmd_argv=[
                sys.executable, "-c",
                f"import sys; sys.stderr.write('Authorization: Bearer {marker}'); sys.exit(1)"])
        self.assertEqual(status, 502)
        self.assertNotIn(marker, json.dumps(body))
        pat = "github_" + "pat_" + "demo" * 9
        self.assertNotIn(pat, server._redact_secret_text("failed " + pat))

    def test_normal_reply_is_not_failure_evidence_on_nonzero_exit(self):
        from loop import cli_engines
        from tests.test_m4_2_cli_contract_replay import _make_py_shim
        text = "The example shows HTTP 503 Service Unavailable"
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": text, "id": "m1"}}
        shim = _make_py_shim(self.root, "review_cli", f"print({json.dumps(message)!r})\nraise SystemExit(1)\n")
        work = self.root / "work"
        work.mkdir()
        with patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1",
                                     "HARNESS_CLI_ENGINES": str(self.root / "cfg.json")}), \
                patch.object(cli_engines, "detect_executable", return_value=(str(shim), True)):
            result = cli_engines.run_cli_turn(engine_id="codex", prompt="hello", cwd=work,
                                              conversation_id="review", run_id="turn", timeout_sec=10)
        self.assertEqual(result["text"], text)
        self.assertFalse(result["ok"])
        self.assertEqual((result["failureCategory"], result["retryable"]), ("unknown", False))
        self.assertFalse(cli_engines.classify_cli_transient_failure(result)[0])

    def test_turn_flag_shared_by_workers_but_isolated_between_runs(self):
        from loop import tools

        def read(run, mark=False):
            token = tools.set_call({"runId": run, "sessionId": "review-flags"})
            try:
                if mark:
                    permissions.mark_turn_injection_suspect(["probe"])
                return permissions.is_turn_injection_suspect()
            finally:
                tools.reset_call(token)

        self.assertFalse(read("first"))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertTrue(pool.submit(read, "first", True).result())
            self.assertEqual(list(pool.map(read, ["first", "second"])), [True, False])
        self.assertTrue(read("first"))
        self.assertFalse(read("second"))

    def test_disjoint_window_and_tab_grant_targets(self):
        target = permissions.desktop_window_grant_target
        identities = [
            target("win:100", pid=5, exe="app.exe", window_create_time=41),
            target("win:100", pid=5, exe="app.exe", window_create_time=42),
            target("win:100", pid=6, exe="app.exe", window_create_time=41),
            target("mac:5:256", pid=5, exe="app"),
            target("mac:5:257", pid=5, exe="app"),
            target("tab:256"), target("tab:257"),
        ]
        self.assertEqual(len(set(identities)), len(identities))

    def test_concurrent_child_budget_counters_and_denial_do_not_cross(self):
        def child(limit):
            provider = _ScriptedUsageProvider([
                {"text": "local", "tool": "echo_step", "usage": {"total_tokens": 9}},
                {"text": "done", "usage": {"total_tokens": 2}},
            ])
            actions = []
            result = loop.run("local step", provider, _make_echo_registry(actions), lambda _: {"ok": True},
                              policy=Policy("workspace", root=self.root), subagent_budget={"maxTokens": limit})
            return result["status"], result["budgetUsage"]["totalTokens"], len(actions)

        with patch.object(permissions, "authorize", side_effect=PermissionError("denied")), \
                ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(child, [9, 15])), [("budget", 9, 0), ("success", 11, 1)])

    def test_unknown_price_reported_cost_stops_before_next_tool(self):
        usage = {"prompt_tokens": 4, "completion_tokens": 2, "costUsd": 0.25}
        self.assertEqual(cost.summarize_usage_cost(usage)["costUsd"], 0.25)
        provider = _ScriptedUsageProvider([{"tool": "echo_step", "usage": usage}, {"text": "end"}])
        actions = []
        with patch.object(permissions, "authorize", side_effect=PermissionError("denied")):
            result = loop.run("local step", provider, _make_echo_registry(actions), lambda _: {"ok": True},
                              policy=Policy("workspace", root=self.root), session_budget={"maxCostUsd": 0.2})
        self.assertEqual((provider.calls, actions), (1, []))
        self.assertTrue(result["budgetExceeded"])
        self.assertEqual(result["budgetUsage"]["costUsd"], 0.25)
