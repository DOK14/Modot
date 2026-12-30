"""Local-only trace, kill/recovery, logging and transport integration."""
import ast
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from loop import context_manager, loop, observability as obs, permissions
from loop.context_inspection import request_owner
from loop.policy import Policy
from loop.provider import Msg, ProviderError
from loop.provider_recovery import Recovery
from tests.test_m4_4_cost_budget import _ScriptedUsageProvider, _make_echo_registry
from tools.context_fixtures import checkpoint_fixture, group


ROOT = Path(__file__).resolve().parents[1]


def rows(path):
    return [json.loads(line) for line in path.read_text("utf8").splitlines()]


class ObservabilityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "trace.jsonl"
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_OTLP_ENDPOINT": "", "HARNESS_OTLP_ALLOW_REMOTE": "",
            "HARNESS_LOG_FORMAT": "", "HARNESS_DATA": str(self.root),
        }))

    def test_real_loop_tree_cache_and_retry_and_legacy_trace(self):
        class RecoverOnce(_ScriptedUsageProvider):
            retries = 1

            def chat(self, messages, tools, should_stop=None):
                if self.calls == 0:
                    with patch("loop.provider.backoff", return_value=0):
                        Recovery(self, should_stop).retry(ProviderError("local", "server"))
                return super().chat(messages, tools, should_stop)

        marker = "private-chat-content"
        provider = RecoverOnce([
            {"text": marker, "tool": "echo_step", "args": {"msg": marker},
             "usage": {"prompt_tokens": 58, "completion_tokens": 8, "prompt_tokens_details": {"cached_tokens": 23}}},
            {"text": "finished"},
        ])
        legacy = self.root / "history.json"
        reg = _make_echo_registry([])
        original = reg.get("echo_step").fn

        def tool(**kwargs):
            time.sleep(0.015)
            return original(**kwargs)

        with patch.object(reg.get("echo_step"), "fn", tool):
            result = loop.run(marker, provider, reg, lambda _: {"ok": True},
                              trace_path=legacy, policy=Policy("workspace", root=self.root), max_turns=4)
        self.assertEqual(result["status"], "success", result.get("why"))
        self.assertEqual(json.loads(legacy.read_text("utf8"))["actions"], result["actions"])
        events = rows(Path(str(legacy) + ".spans.jsonl"))
        self.assertNotIn(marker, str(events))
        opened = {e["spanId"]: e for e in events if e["endMs"] is None}
        done = {e["spanId"]: e for e in events if e["endMs"] is not None}
        self.assertEqual(set(done), set(opened))
        self.assertEqual(len(events), 2 * len(done))
        self.assertEqual(len({e["traceId"] for e in events}), 1)
        self.assertEqual(sum(e["kind"] == "turn" for e in done.values()), 2)
        self.assertEqual(sum(e["kind"] == "model_call" for e in done.values()), 2)
        for event in done.values():
            self.assertEqual(event["durationMs"], event["endMs"] - event["startMs"])
            if event["kind"] == "run":
                self.assertIsNone(event["parentSpanId"])
            else:
                parent = done[event["parentSpanId"]]
                self.assertEqual(parent["kind"], {"turn": "run", "retry": "model_call"}.get(event["kind"], "turn"))
        model = next(e for e in done.values() if e["cacheHit"])
        self.assertEqual((model["cacheReadTokens"], model["retries"]), (23, 1))
        self.assertEqual(next(e for e in done.values() if e["kind"] == "retry")["retries"], 1)
        action = next(e for e in done.values() if e["kind"] == "tool_call")
        self.assertEqual(action["name"], "echo_step")
        self.assertGreaterEqual(action["durationMs"], 10)

    def test_live_approval_and_compaction_boundaries(self):
        f = checkpoint_fixture(self)
        messages = [Msg("system", "scope"), Msg("user", "task")]
        for i in range(16):
            messages.extend(group(str(i), "a" * 6000))
        recorder = obs.TraceRecorder(self.path)
        with recorder.span("turn"):
            with patch.object(permissions, "current", return_value=None), self.assertRaises(permissions.W.Problem):
                permissions.authorize({"kind": "tool", "arguments": {"text": "not-in-trace"}})
            with request_owner(f.session, "executor"):
                context_manager.prepare(f.provider, f.provider._body(messages, []))
        events = rows(self.path)
        self.assertNotIn("not-in-trace", str(events))
        self.assertEqual([(e["kind"], e["status"]) for e in events if e["endMs"] is not None],
                         [("approval", "error"), ("compaction", "ok"), ("turn", "ok")])
        self.assertIsNone(obs._active.get())

    def test_kill_preserves_inflight_and_all_finished_rows(self):
        code = """
import sys, time
from loop.observability import TraceRecorder
r = TraceRecorder(sys.argv[1])
with r.span('turn'):
    for i in range(40):
        with r.span('tool_call', number=i):
            pass
    with r.span('model_call'):
        print('ready', flush=True)
        time.sleep(60)
"""
        with subprocess.Popen([sys.executable, "-B", "-c", code, str(self.path)], cwd=ROOT,
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                self.assertEqual(proc.stdout.readline().strip(), "ready")
            finally:
                proc.kill()
                proc.wait(timeout=10)
        records = rows(self.path)
        self.assertEqual(len(records), 82)
        self.assertEqual(sum(row["endMs"] is not None for row in records), 40)
        self.assertEqual(records[-1]["status"], "started")
        self.assertTrue(all(r["parentSpanId"] == records[0]["spanId"] for r in records[1:]))

    def test_credentials_filtered_before_storage_and_logging(self):
        token = "sk-" + "exampleSecret" * 3
        opaque = "dummy-opaque-credential"
        recorder = obs.TraceRecorder(self.path)
        with recorder.span("tool_call", token, nested=[{"password": opaque}], header="Bearer " + opaque):
            for mode in ("text", "json"):
                stream = io.StringIO()
                with patch.dict(os.environ, {"HARNESS_LOG_FORMAT": mode}), redirect_stderr(stream):
                    obs.get_logger("test").warning("value=%s Authorization: Bearer %s", token, opaque)
                self.assertNotIn(token, stream.getvalue())
                self.assertNotIn(opaque, stream.getvalue())
                if mode == "json":
                    payload = json.loads(stream.getvalue())
                    self.assertEqual(payload["traceId"], recorder.trace_id)
                    self.assertEqual(payload["level"], "WARNING")
        self.assertNotIn(opaque, self.path.read_text("utf8"))
        self.assertNotIn(token, self.path.read_text("utf8"))

    def test_keyboard_interrupt_never_reports_success_to_exporter(self):
        class Interrupted(_ScriptedUsageProvider):
            def chat(self, messages, tools, should_stop=None):
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            loop.run("local", Interrupted([]), _make_echo_registry([]), lambda _: {"ok": True},
                     trace_path=self.path, policy=Policy("workspace", root=self.root))
        done = [e for e in rows(Path(str(self.path) + ".spans.jsonl")) if e["endMs"] is not None]
        self.assertEqual([e["kind"] for e in done], ["model_call", "turn", "run"])
        for event in done:
            self.assertEqual(event["status"], "error")
            data = obs.otlp_payload(event)["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            self.assertEqual(data["status"]["code"], 2)
        self.assertIsNone(obs._active.get())

    def test_non_ascii_boundaries_and_truncation(self):
        value = "demoValue" * 4
        stream = io.StringIO()
        recorder = obs.TraceRecorder(self.path)
        with redirect_stderr(stream):
            for prefix in ("sk-", "github_" + "pat_", "Bearer ", "token="):
                message = "失败提示" + prefix + value + "结束"
                with recorder.span("tool_call", message, reason=message):
                    obs.get_logger("test").error("%s", message)
        self.assertNotIn(value, stream.getvalue())
        self.assertNotIn(value, self.path.read_text("utf8"))
        self.assertNotIn(value[:12], obs.scrub("x" * 181 + " sk-" + value)[:200])

    def test_auxiliary_usage_reports_nested_cache_fields(self):
        from loop import cost
        from types import SimpleNamespace
        usage = {"input_tokens": 13, "output_tokens": 3,
                 "prompt_tokens_details": {"cached_tokens": 5, "cache_creation_tokens": 2}}
        fields = cost.auxiliary_fields(SimpleNamespace(usage=usage))
        self.assertEqual((fields["prompt_cache_hit_tokens"], fields["prompt_cache_write_tokens"]), (5, 2))

    def test_local_otlp_http_json_no_redirects(self):
        seen = []
        received = threading.Event()

        class Sink(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                seen.append((self.path, self.headers["Content-Type"], body))
                self.send_response(307)
                self.send_header("Location", "/other")
                self.end_headers()
                received.set()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        endpoint = "http://127.0.0.1:%s" % server.server_port
        with patch.dict(os.environ, {"HARNESS_OTLP_ENDPOINT": endpoint}):
            recorder = obs.TraceRecorder(self.path)
            with recorder.span("turn"):
                with recorder.span("model_call", password="dummy-private", count=5):
                    pass
        self.assertTrue(received.wait(4))
        obs._exporter.queue.join()
        self.assertEqual(len(seen), 2)
        self.assertNotIn("dummy-private", str(seen))
        for path, mime, body in seen:
            self.assertEqual((path, mime), ("/v1/traces", "application/json"))
            span = body["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
            self.assertRegex(span["spanId"], r"^[a-f0-9]{16}$")
            self.assertEqual(span["traceId"], recorder.trace_id)
            self.assertTrue(span["startTimeUnixNano"].isdigit())
            self.assertGreaterEqual(int(span["endTimeUnixNano"]), int(span["startTimeUnixNano"]))
            self.assertEqual(span["status"]["code"], 1)
        self.assertEqual(seen[0][2]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["parentSpanId"],
                         rows(self.path)[0]["spanId"])

    def test_export_opt_in_bounded_and_nonblocking(self):
        for rejected in ("", "http://example.invalid", "https://192.0.2.1", "http://user@127.0.0.1"):
            self.assertIsNone(obs.otlp_target(rejected))
        self.assertEqual(obs.otlp_target("http://localhost:4318/v1/traces")[1], "127.0.0.1")
        with patch.dict(os.environ, {"HARNESS_OTLP_ALLOW_REMOTE": "1"}):
            self.assertIsNotNone(obs.otlp_target("https://example.invalid"))
        blocked = threading.Event()
        entered = threading.Event()

        def stall(*args):
            entered.set()
            blocked.wait(5)
            raise OSError("local failure")

        with patch.dict(os.environ, {"HARNESS_OTLP_ENDPOINT": "http://127.0.0.1:1"}), \
                patch.object(obs._exporter, "_send", side_effect=stall):
            try:
                recorder = obs.TraceRecorder()
                with recorder.span("turn"):
                    pass
                self.assertTrue(entered.wait(2))
                start = time.monotonic()
                for _ in range(300):
                    with recorder.span("tool_call"):
                        pass
                self.assertLess(time.monotonic() - start, 2)
                self.assertEqual(obs._exporter.queue.qsize(), obs._exporter.queue.maxsize)
            finally:
                blocked.set()
                obs._exporter.queue.join()

    def test_no_diagnostic_print_stderr_in_loop(self):
        found = []
        for path in (ROOT / "loop").rglob("*.py"):
            source = path.read_text("utf-8-sig")
            if "stderr" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "print":
                    if any(k.arg == "file" and ast.unparse(k.value) == "sys.stderr" for k in node.keywords):
                        found.append((path.name, ast.unparse(node)))
        self.assertEqual(len(found), 2)
        self.assertTrue(all(filename == "workroom_kit.py" for filename, _ in found))
        self.assertTrue(any("WORKROOM_ASSERTION_FAILED" in text for _, text in found))
        self.assertTrue(any("result.stderr" in text for _, text in found))
