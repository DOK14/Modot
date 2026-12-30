#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive tests for M7-6: Prompt Cache Hit-Rate Dashboard & Prefix Stability Checker."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cache_metrics as CM, cost as COST
from loop.context_inspection import request_owner
from loop.provider import Msg, OpenAICompatProvider
from loop.session import Session


SAMPLE_TOOLS = [
    {
        "name": "read_file",
        "description": "Read a workspace file.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "start": {"type": "integer"}},
            "required": ["path"],
        },
    },
    {
        "name": "run_check",
        "description": "Run a read-only check command.",
        "parameters": {
            "type": "object",
            "properties": {"cmd": {"type": "string"}, "timeout": {"type": "integer"}},
            "required": ["cmd"],
        },
    },
    {
        "name": "search_files",
        "description": "Search workspace text.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
]

STABLE_SYSTEM_PROMPT = (
    "You are a precise coding assistant operating in a sandboxed project workspace. "
    "Prefer minimal targeted edits and verify every change with automated tests."
)


class TestCacheMetricsCore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.prices_path = self.root / ".harness" / "prices.json"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "HARNESS_DATA": str(self.root),
                    "HARNESS_PRICES": str(self.prices_path),
                },
            )
        )
        CM.reset_cache_metrics(clear_disk=True)

    def test_ten_turn_consecutive_stable_session_acceptance(self):
        """Acceptance criterion: 10-turn stable prefix meets >= 0.70 hit rate, 0 drift, > $0 savings."""
        sid = "sess-ten-turn-stable"
        for turn in range(1, 11):
            is_cold = turn == 1
            prompt_tokens = 10_000 + (turn - 1) * 150
            cache_read = 0 if is_cold else 8_800
            cache_write = 8_800 if is_cold else 0
            body = {
                "model": "claude-sonnet-4-5",
                "messages": [
                    {"role": "system", "content": STABLE_SYSTEM_PROMPT},
                    {"role": "user", "content": f"Turn {turn} user instruction"},
                ],
                "tools": [{"type": "function", "function": t} for t in SAMPLE_TOOLS],
            }
            rec = COST.record_turn_usage(
                {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 320,
                    "prompt_cache_hit_tokens": cache_read,
                    "prompt_cache_write_tokens": cache_write,
                },
                session_id=sid,
                model="claude-sonnet-4-5",
                body=body,
            )
            self.assertIsNotNone(rec)
            if not is_cold:
                self.assertGreaterEqual(rec["hitRate"], 0.75)

        summary = CM.get_cache_metrics_summary(session_id=sid, limit_turns=20)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["global"]["turns"], 10)
        self.assertEqual(summary["session"]["turns"], 10)
        self.assertEqual(summary["session"]["sessionId"], sid)
        self.assertGreaterEqual(summary["global"]["hitRate"], 0.70)
        self.assertGreaterEqual(summary["session"]["hitRate"], 0.70)
        self.assertGreater(summary["global"]["estimatedSavingsUsd"], 0.0)
        self.assertGreater(summary["session"]["estimatedSavingsUsd"], 0.0)
        self.assertEqual(summary["global"]["cacheWriteTokens"], 8_800)
        self.assertEqual(summary["global"]["cacheReadTokens"], 9 * 8_800)

        ps = summary["prefixStability"]
        self.assertTrue(ps["stable"])
        self.assertEqual(ps["consecutiveStableTurns"], 10)
        self.assertEqual(ps["driftCount"], 0)
        self.assertEqual(ps["drifts"], [])
        self.assertEqual(len(ps["lastPrefixHash"]), 64)
        self.assertEqual(len(summary["recentTurns"]), 10)

        required_turn_keys = {
            "ts", "sessionId", "model", "inputTokens", "cacheReadTokens",
            "cacheWriteTokens", "outputTokens", "hitRate", "estimatedSavingsUsd",
            "prefixHash", "systemHash", "toolsHash",
        }
        for row in summary["recentTurns"]:
            self.assertTrue(required_turn_keys.issubset(row.keys()))
            self.assertEqual(row["prefixHash"], ps["lastPrefixHash"])

        # Verify atomic JSON persistence survives cold memory reload.
        disk_path = CM.metrics_path()
        self.assertTrue(disk_path.is_file())
        CM.reset_cache_metrics(clear_disk=False)
        reloaded = CM.get_cache_metrics_summary(session_id=sid, limit_turns=10)
        self.assertEqual(reloaded["global"], summary["global"])
        self.assertEqual(reloaded["prefixStability"], summary["prefixStability"])
        self.assertEqual(len(reloaded["recentTurns"]), 10)

    def test_drift_detection_volatile_timestamp_injected_on_turn_5(self):
        """Injecting a volatile ISO timestamp on turn 5 triggers timestamp_or_nonce_detected."""
        sid = "sess-drift-ts-inject"
        for turn in range(1, 7):
            sys_prompt = STABLE_SYSTEM_PROMPT
            if turn == 5:
                sys_prompt = f"{STABLE_SYSTEM_PROMPT}\nCurrent time: 2026-12-30T09:35:01Z"
            elif turn == 6:
                sys_prompt = f"{STABLE_SYSTEM_PROMPT}\nCurrent time: 2026-12-30T09:35:09Z"
            CM.record_turn(
                session_id=sid,
                model="deepseek-chat",
                input_tokens=8000,
                cache_read_tokens=0 if turn in (1, 5, 6) else 6800,
                cache_write_tokens=8000 if turn in (1, 5, 6) else 0,
                output_tokens=200,
                system_prompt=sys_prompt,
                tools=SAMPLE_TOOLS,
            )

        summary = CM.get_cache_metrics_summary(session_id=sid)
        ps = summary["prefixStability"]
        self.assertFalse(ps["stable"])
        self.assertEqual(ps["driftCount"], 2)
        self.assertEqual(ps["drifts"][0]["turnIndex"], 5)
        self.assertEqual(ps["drifts"][0]["cause"], CM.CAUSE_TIMESTAMP_OR_NONCE)
        self.assertEqual(ps["drifts"][1]["turnIndex"], 6)
        self.assertEqual(ps["drifts"][1]["cause"], CM.CAUSE_TIMESTAMP_OR_NONCE)
        self.assertNotEqual(ps["drifts"][0]["prevHash"], ps["drifts"][0]["nextHash"])
        self.assertTrue(ps["drifts"][0]["hint"])

    def test_drift_detection_tool_order_changed_on_turn_5(self):
        """Reordering identical tool definitions on turn 5 triggers tool_order_changed."""
        sid = "sess-drift-tool-order"
        reordered = [SAMPLE_TOOLS[1], SAMPLE_TOOLS[0], SAMPLE_TOOLS[2]]
        for turn in range(1, 6):
            CM.record_turn(
                session_id=sid,
                model="gpt-4o",
                input_tokens=6000,
                cache_read_tokens=0 if turn in (1, 5) else 5000,
                cache_write_tokens=6000 if turn in (1, 5) else 0,
                output_tokens=150,
                system_prompt=STABLE_SYSTEM_PROMPT,
                tools=reordered if turn == 5 else SAMPLE_TOOLS,
            )

        ps = CM.get_cache_metrics_summary(session_id=sid)["prefixStability"]
        self.assertFalse(ps["stable"])
        self.assertEqual(ps["driftCount"], 1)
        self.assertEqual(ps["drifts"][0]["turnIndex"], 5)
        self.assertEqual(ps["drifts"][0]["cause"], CM.CAUSE_TOOL_ORDER_CHANGED)

    def test_drift_detection_tool_schema_and_system_prompt_changed(self):
        """Distinguish tool_schema_changed and genuine system_prompt_changed (even with static date)."""
        modified_tools = [
            SAMPLE_TOOLS[0],
            SAMPLE_TOOLS[1],
            {
                "name": "search_files",
                "description": "Search workspace text with regex.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "regex": {"type": "boolean"},
                    },
                    "required": ["query"],
                },
            },
        ]
        schema_audit = CM.audit_prefix_stability([
            {"system": STABLE_SYSTEM_PROMPT, "tools": SAMPLE_TOOLS},
            {"system": STABLE_SYSTEM_PROMPT, "tools": SAMPLE_TOOLS},
            {"system": STABLE_SYSTEM_PROMPT, "tools": modified_tools},
        ])
        self.assertFalse(schema_audit["stable"])
        self.assertEqual(schema_audit["driftCount"], 1)
        self.assertEqual(schema_audit["drifts"][0]["turnIndex"], 3)
        self.assertEqual(schema_audit["drifts"][0]["cause"], CM.CAUSE_TOOL_SCHEMA_CHANGED)

        prompt_audit = CM.audit_prefix_stability([
            {"system": "Release policy 2026-01-01: Mode A.", "tools": SAMPLE_TOOLS},
            {"system": "Release policy 2026-01-01: Mode B with strict checks.", "tools": SAMPLE_TOOLS},
        ])
        self.assertFalse(prompt_audit["stable"])
        self.assertEqual(prompt_audit["driftCount"], 1)
        self.assertEqual(prompt_audit["drifts"][0]["cause"], CM.CAUSE_SYSTEM_PROMPT_CHANGED)

    def test_pure_audit_prefix_stability_ignores_dict_key_ordering(self):
        """Canonical JSON key sorting keeps identical schemas stable across 10 turns."""
        tool_reordered_keys = [
            {
                "parameters": {
                    "required": ["path"],
                    "properties": {"start": {"type": "integer"}, "path": {"type": "string"}},
                    "type": "object",
                },
                "description": "Read a workspace file.",
                "name": "read_file",
            },
            SAMPLE_TOOLS[1],
            SAMPLE_TOOLS[2],
        ]
        turns = [
            {
                "system": STABLE_SYSTEM_PROMPT,
                "tools": SAMPLE_TOOLS if i % 2 == 0 else tool_reordered_keys,
            }
            for i in range(10)
        ]
        report = CM.audit_prefix_stability(turns)
        self.assertTrue(report["stable"])
        self.assertEqual(report["turns"], 10)
        self.assertEqual(report["consecutiveStableTurns"], 10)
        self.assertEqual(report["driftCount"], 0)
        self.assertEqual(len(set(report["prefixHashes"])), 1)

    def test_zero_raw_prompt_secrets_persisted(self):
        """Raw system prompts and secret tokens must NEVER appear in summary or metrics JSON."""
        secret_marker = "sk-test-fixture-zero-leak-0123456789abcdef"
        prompt_marker = "CONFIDENTIAL_INTERNAL_DIRECTIVE_DO_NOT_PERSIST"
        sid = "sess-secret-safety"
        CM.record_turn(
            session_id=sid,
            model="claude-sonnet-4-5",
            input_tokens=4000,
            cache_read_tokens=0,
            cache_write_tokens=4000,
            system_prompt=f"{prompt_marker} token={secret_marker} nonce=abc12345",
            tools=SAMPLE_TOOLS,
        )
        CM.record_turn(
            session_id=sid,
            model="claude-sonnet-4-5",
            input_tokens=4000,
            cache_read_tokens=0,
            cache_write_tokens=4000,
            system_prompt=f"{prompt_marker} token={secret_marker} nonce=xyz98765",
            tools=SAMPLE_TOOLS,
        )

        summary_text = json.dumps(CM.get_cache_metrics_summary(session_id=sid))
        disk_text = CM.metrics_path().read_text(encoding="utf-8")
        for blob in (summary_text, disk_text):
            self.assertNotIn(secret_marker, blob)
            self.assertNotIn(prompt_marker, blob)
            self.assertNotIn("abc12345", blob)
            self.assertNotIn("xyz98765", blob)

    def test_anthropic_uncached_input_normalization_and_configured_pricing(self):
        """Anthropic raw uncached input_tokens normalizes cleanly and respects prices.json."""
        COST.set_price("custom-cache-model", 10.0, 30.0)
        rec = COST.record_turn_usage(
            {
                "input_tokens": 500,
                "output_tokens": 200,
                "cache_read_input_tokens": 8_500,
                "cache_creation_input_tokens": 1_000,
            },
            session_id="sess-anthropic",
            model="custom-cache-model",
            body={"messages": [{"role": "system", "content": STABLE_SYSTEM_PROMPT}], "tools": []},
        )
        self.assertIsNotNone(rec)
        # Effective input = 500 + 8500 + 1000 = 10000 -> hitRate = 0.85
        self.assertEqual(rec["inputTokens"], 10_000)
        self.assertEqual(rec["cacheReadTokens"], 8_500)
        self.assertEqual(rec["cacheWriteTokens"], 1_000)
        self.assertAlmostEqual(rec["hitRate"], 0.85, places=4)
        # 8500 / 1e6 * $10 * 0.75 = $0.06375
        self.assertAlmostEqual(rec["estimatedSavingsUsd"], 0.06375, places=5)

        # Verify cost.py billing math itself is untouched.
        tc = COST.turn_cost("custom-cache-model", 10_000, 1_000)
        self.assertAlmostEqual(tc["cost"], (10_000 * 10.0 + 1_000 * 30.0) / 1_000_000, places=9)
        self.assertIsNone(COST.turn_cost("unpriced-model-x", 1000, 100)["cost"])

    def test_bounded_history_cap_and_thread_safety(self):
        """Storage caps turns at MAX_TURNS and survives concurrent multi-thread writes."""
        errors: list[Exception] = []

        def worker(tid: int):
            try:
                for i in range(70):
                    CM.record_turn(
                        session_id=f"sess-mt-{tid}",
                        model="gpt-4o-mini",
                        input_tokens=1000,
                        cache_read_tokens=800,
                        output_tokens=50,
                        system_prompt=STABLE_SYSTEM_PROMPT,
                        tools=SAMPLE_TOOLS,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(errors, [])
        # 8 * 70 = 560 turns > MAX_TURNS (500) -> bounded to 500.
        summary = CM.get_cache_metrics_summary(limit_turns=600)
        self.assertEqual(summary["global"]["turns"], CM.MAX_TURNS)
        self.assertEqual(len(summary["recentTurns"]), CM.MAX_TURNS)
        disk_doc = json.loads(CM.metrics_path().read_text(encoding="utf-8"))
        self.assertEqual(len(disk_doc["turns"]), CM.MAX_TURNS)

    def test_cross_process_updates_visible_without_reset_and_multiprocess_filelock(self):
        """External child-process writes appear immediately on read and never clobber under FileLock."""
        # 1. Warm parent cache while metrics file does not yet exist (simulating server.py startup).
        initial = CM.get_cache_metrics_summary(session_id="sess-subproc")
        self.assertEqual(initial["global"]["turns"], 0)
        self.assertEqual(initial["session"]["turns"], 0)

        env = dict(os.environ, HARNESS_DATA=str(self.root), PYTHONDONTWRITEBYTECODE="1")
        child_script = "\n".join([
            "import sys",
            "sys.path.insert(0, sys.argv[1])",
            "from loop import cache_metrics as CM",
            "sid, count, drift = sys.argv[2], int(sys.argv[3]), sys.argv[4] == '1'",
            "for i in range(count):",
            "    sp = 'Static system prefix' + (f'\\nNow: 2026-12-30T09:35:0{i}Z' if (drift and i == count - 1) else '')",
            "    CM.record_turn(session_id=sid, model='deepseek-chat', input_tokens=4000,",
            "        cache_read_tokens=0 if (i == 0 and not drift) else 3400, output_tokens=100, system_prompt=sp, tools=[])",
        ])
        # 2. Child process writes 3 stable turns; parent must see them immediately with NO reset_cache_metrics().
        proc1 = subprocess.run(
            [sys.executable, "-B", "-c", child_script, str(ROOT), "sess-subproc", "3", "0"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        after1 = CM.get_cache_metrics_summary(session_id="sess-subproc")
        self.assertEqual(after1["session"]["turns"], 3)
        self.assertTrue(after1["prefixStability"]["stable"])
        self.assertEqual(after1["prefixStability"]["consecutiveStableTurns"], 3)

        # 3. Second child appends 2 turns with volatile timestamp drift on turn 5.
        proc2 = subprocess.run(
            [sys.executable, "-B", "-c", child_script, str(ROOT), "sess-subproc", "2", "1"],
            env=env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        after2 = CM.get_cache_metrics_summary(session_id="sess-subproc")
        self.assertEqual(after2["session"]["turns"], 5)
        self.assertFalse(after2["prefixStability"]["stable"])
        self.assertEqual(after2["prefixStability"]["driftCount"], 1)
        self.assertEqual(after2["prefixStability"]["drifts"][0]["cause"], CM.CAUSE_TIMESTAMP_OR_NONCE)

        # 4. Three concurrent child processes writing 10 turns each -> all 30 turns preserved (0 lost writes).
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", child_script, str(ROOT), f"sess-mp-{idx}", "10", "0"],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for idx in range(3)
        ]
        for p in procs:
            _, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
        after_mp = CM.get_cache_metrics_summary(limit_turns=50)
        self.assertEqual(after_mp["global"]["turns"], 35)  # 5 + 3 * 10
        for idx in range(3):
            self.assertEqual(CM.get_cache_metrics_summary(session_id=f"sess-mp-{idx}")["session"]["turns"], 10)

        # 5. External removal of metrics file immediately invalidates cached summary.
        CM.metrics_path().unlink()
        self.assertEqual(CM.get_cache_metrics_summary()["global"]["turns"], 0)


class TestProviderIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.enterContext(patch.dict(os.environ, {"HARNESS_DATA": str(self.root)}))
        CM.reset_cache_metrics(clear_disk=True)

    def _start_mock_server(self, responses: list[tuple[str, bytes]]):
        idx = [0]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                if length:
                    self.rfile.read(length)
                ctype, payload = responses[min(idx[0], len(responses) - 1)]
                idx[0] += 1
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close(), th.join(timeout=5)))
        return srv.server_port

    def _make_provider(self, port: int, model: str = "deepseek-chat") -> OpenAICompatProvider:
        pv = object.__new__(OpenAICompatProvider)
        pv.base_url = f"http://127.0.0.1:{port}/v1"
        pv.api_key = "test-fixture-key"
        pv.model = model
        pv.profile = "HARNESS"
        pv.wire_api = "chat_completions"
        pv.model_capabilities = {}
        pv.reasoning_effort = ""
        pv.adaptive_efforts = ()
        pv.model_output_limit = None
        pv.max_tokens = 2048
        pv.max_tokens_source = "explicit"
        pv.request_context_limit = 0
        pv.request_guard = None
        pv.timeout = 5
        pv.connect_timeout = 2.0
        pv.stream_idle_timeout = 5
        pv.first_chunk_timeout = 5
        pv.error_body_timeout = 2.0
        pv.retries = 0
        pv.recovery_seconds = 2
        pv.network_recovery_seconds = 2
        pv.wait_for_network = False
        pv.proxy = "offline"
        pv._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return pv

    def test_provider_request_stamps_prefix_and_records_ten_turns_end_to_end(self):
        """Real OpenAICompatProvider chat & chat_stream record 10-turn cache metrics & prefix stability."""
        responses: list[tuple[str, bytes]] = []
        for turn in range(1, 11):
            usage = {
                "prompt_tokens": 10_000,
                "completion_tokens": 120,
                "total_tokens": 10_120,
                "prompt_cache_hit_tokens": 0 if turn == 1 else 8_600,
                "prompt_cache_write_tokens": 8_600 if turn == 1 else 0,
            }
            if turn <= 5:
                body = json.dumps({
                    "choices": [{"message": {"role": "assistant", "content": f"ok {turn}"}, "finish_reason": "stop"}],
                    "usage": usage,
                }).encode("utf-8")
                responses.append(("application/json", body))
            else:
                sse = (
                    f'data: {json.dumps({"choices": [{"delta": {"content": f"stream {turn}"}, "finish_reason": "stop"}]})}\n\n'
                    f'data: {json.dumps({"choices": [], "usage": usage})}\n\n'
                    "data: [DONE]\n\n"
                ).encode("utf-8")
                responses.append(("text/event-stream", sse))
        # 11th response for the non-streaming auxiliary context-summary call
        responses.append((
            "application/json",
            json.dumps({
                "choices": [{"message": {"role": "assistant", "content": "summary ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580},
            }).encode("utf-8"),
        ))

        port = self._start_mock_server(responses)
        pv = self._make_provider(port, model="deepseek-chat")
        sess_dir = self.root / "runs" / "sess-provider-e2e"
        sess_dir.mkdir(parents=True, exist_ok=True)
        sess = Session(sess_dir)

        with patch("loop.context_manager.prepare", side_effect=lambda p, b, s: b), \
             patch("loop.attachments.check_submission_access"), \
             patch("loop.completion_review.before_request"), \
             patch("loop.context_inspection.capture", return_value=None):
            # First check _request directly stamps _prefix_fingerprint.
            sample_body = pv._body(
                [Msg("system", STABLE_SYSTEM_PROMPT), Msg("user", "ping")],
                SAMPLE_TOOLS,
            )
            req = pv._request(sample_body)
            fp = getattr(req, "_prefix_fingerprint", None)
            self.assertIsInstance(fp, dict)
            self.assertEqual(len(fp["prefixHash"]), 64)
            self.assertEqual(len(fp["systemHash"]), 64)
            self.assertEqual(len(fp["toolsHash"]), 64)

            with request_owner(sess, "executor"):
                for turn in range(1, 11):
                    msgs = [
                        Msg("system", STABLE_SYSTEM_PROMPT),
                        Msg("user", f"Task turn {turn}"),
                    ]
                    if turn <= 5:
                        rep = pv.chat(msgs, SAMPLE_TOOLS)
                        self.assertEqual(rep.text, f"ok {turn}")
                    else:
                        rep = pv.chat_stream(msgs, SAMPLE_TOOLS)
                        self.assertEqual(rep.text, f"stream {turn}")

                # Auxiliary context-summary call with a different system prompt must NOT cause drift!
                sess.context_summary_active = True
                try:
                    pv.chat([Msg("system", "Summarize prior conversation."), Msg("user", "go")], [])
                finally:
                    sess.context_summary_active = False

        summary = CM.get_cache_metrics_summary(session_id="sess-provider-e2e", limit_turns=20)
        self.assertTrue(summary["ok"])
        self.assertGreaterEqual(summary["session"]["hitRate"], 0.70)
        self.assertGreater(summary["session"]["estimatedSavingsUsd"], 0.0)
        ps = summary["prefixStability"]
        self.assertTrue(ps["stable"])
        self.assertEqual(ps["consecutiveStableTurns"], 10)
        self.assertEqual(ps["driftCount"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
