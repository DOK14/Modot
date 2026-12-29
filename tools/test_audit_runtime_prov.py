"""Comprehensive audit regression tests for runtime, provider, limits, server, queue, and workspace routes."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bin import server
from loop import cli_warm_pool, control, limits, operations, subtasks as S, workbench as W
from loop.context_inspection import request_owner
from loop.provider import FallbackProvider, Msg, OpenAICompatProvider, ProviderError, StreamProgress
from loop.session import Session
from tools.test_conversations import ConversationFixture


def _load_module(name: str, rel_path: str):
    path = Path(__file__).resolve().parent.parent / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class P0ProviderConnectTimeoutTests(unittest.TestCase):
    """P0-4: Connect timeout, finite network recovery budget, and bounded connecting retries + FallbackProvider."""

    def _new_provider(self, base_url: str, *, model: str = "m-primary", retries: int = 1,
                      connect_timeout: float = 0.2, timeout: float = 300.0,
                      recovery_seconds: float = 10.0) -> OpenAICompatProvider:
        pv = OpenAICompatProvider(base_url=base_url, api_key="fixture-key", model=model)
        pv.timeout = timeout
        pv.connect_timeout = connect_timeout
        pv.retries = retries
        pv.recovery_seconds = recovery_seconds
        pv.wait_for_network = True
        return pv

    def test_defaults_have_connect_timeout_and_finite_network_recovery(self):
        with patch.dict(os.environ, {}, clear=False):
            env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
            with patch.dict(os.environ, env, clear=True), \
                 patch.object(OpenAICompatProvider, "_read_creds", return_value={}):
                pv = OpenAICompatProvider(base_url="https://example.invalid/v1", api_key="k", model="m")
                self.assertEqual(pv.timeout, 300)
                self.assertEqual(pv.connect_timeout, 20.0)
                self.assertEqual(pv.network_recovery_seconds, 90)

    def test_observed_connection_uses_connect_timeout_and_restores_socket_timeout(self):
        recorded: list[tuple[str, object]] = []

        class FakeSock:
            def __init__(self, timeout):
                self.timeout = timeout

            def settimeout(self, t):
                self.timeout = t
                recorded.append(("settimeout", t))

        class FakeHTTPConn:
            def __init__(self, host, timeout=300):
                self.host = host
                self.timeout = timeout
                self.sock = None

            def connect(self):
                recorded.append(("connect_timeout", self.timeout))
                self.sock = FakeSock(self.timeout)

            def request(self, *args, **kwargs):
                pass

        class FakeBaseHandler:
            def do_open(self, http_class, req, **kwargs):
                conn = http_class("example.invalid", timeout=300)
                conn.connect()
                return conn

        from loop.provider import _ObserveModelSend

        class TestHandler(_ObserveModelSend, FakeBaseHandler):
            pass

        req = urllib.request.Request("http://example.invalid/v1/chat/completions")
        req._stream_progress = StreamProgress()
        req._connect_timeout = 15.0

        conn = TestHandler().do_open(FakeHTTPConn, req)
        self.assertEqual(recorded[0], ("connect_timeout", 15.0))
        self.assertEqual(conn.timeout, 300)
        self.assertEqual(recorded[1], ("settimeout", 300))
        self.assertEqual(conn.sock.timeout, 300)

    def test_connecting_hang_times_out_fast_is_retry_capped_and_triggers_fallback(self):
        # Primary hangs inside opener.open before sent_at is set (simulating blackholed TCP/TLS connect).
        release_primary = threading.Event()
        primary_attempts = {"n": 0}

        def hanging_open(req, timeout=None):
            primary_attempts["n"] += 1
            release_primary.wait(5.0)
            raise TimeoutError("timed out")

        # Backup succeeds immediately over a real local HTTP server.
        ok_sse = b'data: {"choices":[{"delta":{"content":"from-backup"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

        class OkHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0") or "0"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(ok_sse)

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), OkHandler)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        self.addCleanup(lambda: (release_primary.set(), srv.shutdown(), srv.server_close(), t.join(timeout=2)))

        primary = self._new_provider("http://127.0.0.1:9/v1", model="primary", retries=1, connect_timeout=0.18, timeout=300.0)
        # Even if caller explicitly clears network_recovery_seconds=None, connecting TimeoutError MUST remain bounded.
        primary.network_recovery_seconds = None
        primary._opener.open = hanging_open

        backup = self._new_provider(f"http://127.0.0.1:{srv.server_port}/v1", model="backup", retries=1, connect_timeout=2.0)

        switches = []
        fb = FallbackProvider([primary, backup], on_switch=switches.append, quiet=True)
        with tempfile.TemporaryDirectory() as td:
            sess = Session(td)
            sess.run_id = uuid.uuid4().hex
            sess.request_context_limit = 131072
            t0 = time.monotonic()
            with patch("loop.provider.backoff", return_value=0.02), \
                 patch("loop.context_manager.prepare", side_effect=lambda p, b, s: b), \
                 request_owner(sess, "executor"):
                reply = fb.chat_stream([Msg("user", "hello")], [], should_stop=lambda: False)
            elapsed = time.monotonic() - t0

        self.assertEqual(reply.text, "from-backup")
        self.assertEqual(primary_attempts["n"], 2, "retries=1 -> max 2 attempts on connecting timeout")
        self.assertLess(elapsed, 2.0, "must not hang 300s or loop infinitely")
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0]["kind"], "recovery_exhausted")

    def test_nonstream_connecting_timeout_bounded_by_retries(self):
        release = threading.Event()
        attempts = {"n": 0}

        def hanging_open(req, timeout=None):
            attempts["n"] += 1
            release.wait(5.0)
            raise TimeoutError("timed out")

        self.addCleanup(release.set)
        pv = self._new_provider("http://127.0.0.1:9/v1", model="primary-json", retries=1, connect_timeout=0.18, timeout=300.0)
        pv.network_recovery_seconds = None
        pv._opener.open = hanging_open

        with tempfile.TemporaryDirectory() as td:
            sess = Session(td)
            sess.run_id = uuid.uuid4().hex
            t0 = time.monotonic()
            with patch("loop.provider.backoff", return_value=0.02), \
                 patch("loop.context_manager.prepare", side_effect=lambda p, b, s: b), \
                 request_owner(sess, "executor"), \
                 self.assertRaises(ProviderError) as ctx:
                pv.chat([Msg("user", "hi")], [], should_stop=lambda: False)
            elapsed = time.monotonic() - t0

        self.assertEqual(ctx.exception.kind, "recovery_exhausted")
        self.assertTrue(ctx.exception.can_fallback)
        self.assertEqual(attempts["n"], 2)
        self.assertLess(elapsed, 2.0)

    def test_pure_offline_wait_has_finite_deadline(self):
        pv = self._new_provider("http://127.0.0.1:9/v1", model="offline-model", retries=10, connect_timeout=2.0)
        pv.network_recovery_seconds = 0.25
        pv._opener.open = MagicMock(side_effect=ConnectionRefusedError("refused"))

        with tempfile.TemporaryDirectory() as td:
            sess = Session(td)
            sess.run_id = uuid.uuid4().hex
            t0 = time.monotonic()
            with patch("loop.provider.backoff", return_value=0.04), \
                 patch("loop.context_manager.prepare", side_effect=lambda p, b, s: b), \
                 request_owner(sess, "executor"), \
                 self.assertRaises(ProviderError) as ctx:
                pv.chat_stream([Msg("user", "hi")], [], should_stop=lambda: False)
            elapsed = time.monotonic() - t0

        self.assertEqual(ctx.exception.kind, "recovery_exhausted")
        self.assertLess(elapsed, 1.5)


class P1LimitsNegativeCacheAndStartupProbeTests(unittest.TestCase):
    """P1-4: Negative cache TTL (900s), default 0.0 compatibility, stop-responsiveness, and L1-before-probe."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.enterContext(patch.dict(os.environ, {"HARNESS_DATA": self._tmp.name}, clear=False))

    def test_negative_ttl_caches_failures_and_expires_and_default_zero_retries(self):
        route = ("https://slow.example/v1", "key-1", "model-x")
        row = {"id": "model-x", "context_window": 256000, "max_output_tokens": 16384}

        # 1) Default negative_ttl=0.0 keeps legacy retry behavior (no negative cache written).
        replies_default = [ConnectionResetError(), io.BytesIO(b'{"data":[]}'),
                           io.BytesIO(json.dumps({"data": [row]}).encode())]
        with patch("loop.limits._open_catalogue", side_effect=replies_default) as mock_open:
            self.assertEqual(limits.probe_limits(*route), (None, None))
            self.assertEqual(limits.probe_limits(*route), (None, None))
            self.assertEqual(limits.probe_limits(*route), (256000, 16384))
            self.assertEqual(mock_open.call_count, 3)

        # 2) negative_ttl=900.0 writes negative cache and avoids repeated probes + lock stalls.
        route2 = ("https://blackhole.example/v1", "key-2", "model-y")
        with patch("loop.limits._open_catalogue", side_effect=TimeoutError("timed out")) as mock_open:
            self.assertEqual(limits.probe_limits(*route2, timeout=2.0, negative_ttl=900.0), (None, None))
            t0 = time.monotonic()
            for _ in range(5):
                self.assertEqual(limits.probe_limits(*route2, timeout=2.0, negative_ttl=900.0), (None, None))
            self.assertLess(time.monotonic() - t0, 0.35 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
            self.assertEqual(mock_open.call_count, 1)

        # Negative cache is ignored when negative_ttl=0.0 and overwritten when positive data arrives.
        with patch("loop.limits._open_catalogue",
                   return_value=io.BytesIO(json.dumps({"data": [{"id": "model-y", "context_window": 128000}]}).encode())) as mock_open:
            self.assertEqual(limits.probe_limits(*route2, timeout=2.0, negative_ttl=0.0), (128000, None))
            self.assertEqual(mock_open.call_count, 1)

        # 3) Short TTL expires cleanly and re-probes.
        route3 = ("https://expire.example/v1", "key-3", "model-z")
        calls = {"n": 0}

        def flaky(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionResetError("transient")
            return io.BytesIO(json.dumps({"data": [{"id": "model-z", "context_window": 65536}]}).encode())

        with patch("loop.limits._open_catalogue", side_effect=flaky):
            self.assertEqual(limits.probe_limits(*route3, timeout=2.0, negative_ttl=0.15), (None, None))
            self.assertEqual(limits.probe_limits(*route3, timeout=2.0, negative_ttl=0.15), (None, None))
            self.assertEqual(calls["n"], 1)
            time.sleep(0.2)
            self.assertEqual(limits.probe_limits(*route3, timeout=2.0, negative_ttl=0.15), (65536, None))
            self.assertEqual(calls["n"], 2)

    def test_concurrent_probes_share_negative_cache_without_double_stall(self):
        route = ("https://concurrent.example/v1", "key-c", "model-c")
        calls = {"n": 0}

        def slow_fail(req, timeout=None):
            calls["n"] += 1
            time.sleep(0.18)
            raise TimeoutError("slow")

        with patch("loop.limits._open_catalogue", side_effect=slow_fail):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futs = [pool.submit(limits.probe_limits, *route, timeout=2.0, negative_ttl=900.0) for _ in range(2)]
                self.assertEqual([f.result() for f in futs], [(None, None), (None, None)])
        self.assertEqual(calls["n"], 1)

    def test_should_stop_aborts_probe_fast_without_writing_negative_cache(self):
        route = ("https://hang.example/v1", "key-s", "model-s")
        release = threading.Event()
        self.addCleanup(release.set)

        def hang_open(req, timeout=None):
            release.wait(5.0)
            raise TimeoutError("hang")

        t0 = time.monotonic()
        with patch("loop.limits._open_catalogue", side_effect=hang_open):
            res = limits.probe_limits(
                *route, timeout=4.0, negative_ttl=900.0,
                should_stop=lambda: (time.monotonic() - t0) >= 0.12,
            )
        elapsed = time.monotonic() - t0
        self.assertEqual(res, (None, None))
        self.assertLess(elapsed, 1.0 * max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0"))))
        cache_file = limits._cache_path(dict(base_url=route[0], model=route[2], api_key=route[1]))
        self.assertFalse(cache_file.exists(), "user-stopped probe must not write negative cache")

    def test_run_task_prepare_run_context_uses_short_timeout_and_honors_stop(self):
        rt_mod = _load_module("modot_run_task_p1_4", "bin/run-task.py")
        prov = SimpleNamespace(
            base_url="https://api.example/v1",
            api_key="k",
            model="m",
            model_capabilities={},
            model_output_limit=None,
            max_tokens=128000,
        )
        args = SimpleNamespace(ctx=0, no_compact=True)

        # Stopped before probe -> probe_limits not called at all.
        with patch("loop.limits.probe_limits") as mock_probe, \
             patch.object(rt_mod.CH, "load_config", return_value={"context_limit": 1048576}):
            rt_mod._prepare_run_context(args, prov, should_stop=lambda: True)
            mock_probe.assert_not_called()

        # Not stopped -> calls probe_limits with timeout<=4.0 and negative_ttl=900.0.
        with patch("loop.limits.probe_limits", return_value=(None, None)) as mock_probe, \
             patch.object(rt_mod.CH, "load_config", return_value={"context_limit": 1048576}):
            rt_mod._prepare_run_context(args, prov, should_stop=lambda: False)
            mock_probe.assert_called_once()
            self.assertLessEqual(mock_probe.call_args.kwargs["timeout"], 4.0)
            self.assertEqual(mock_probe.call_args.kwargs["negative_ttl"], 900.0)

    def test_run_task_main_emits_l1_run_config_before_probe_limits(self):
        rt_mod = _load_module("modot_run_task_l1_order", "bin/run-task.py")
        root = Path(self._tmp.name)
        sess_dir = root / "runs" / "sessions" / "sess-l1-order"
        sess_dir.mkdir(parents=True, exist_ok=True)
        task_file = root / "task.md"
        task_file.write_text("hello", encoding="utf-8")
        out_file = root / "out.md"

        order = []

        class FakeProvider:
            name = "fake"
            model = "fake-model"
            profile = "HARNESS"
            base_url = "https://slow.example/v1"
            api_key = "k"
            model_capabilities = {}
            model_output_limit = None
            max_tokens = 128000
            supports_stream = False
            label = "fake-model"

        def spy_probe(*args, **kwargs):
            # Inspect events.jsonl AT THE MOMENT probe_limits runs: L1 run_config MUST already be written!
            ev_path = sess_dir / "events.jsonl"
            acts = []
            if ev_path.exists():
                acts = [json.loads(ln).get("act") for ln in ev_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            order.append(("probe", acts, kwargs.get("timeout"), kwargs.get("negative_ttl")))
            # Trigger stop right during probe so main exits cleanly without running the full loop.
            control.request_stop(sess_dir, why="stop during probe", after_turn=False)
            return None, None

        created_leases = []
        orig_lease = rt_mod.Lease

        def track_lease(*largs, **lkwargs):
            obj = orig_lease(*largs, **lkwargs)
            created_leases.append(obj)
            return obj

        orig_cwd = os.getcwd()
        try:
            with patch.object(rt_mod.PR, "chain_from_env", return_value=FakeProvider()), \
                 patch("loop.limits.probe_limits", side_effect=spy_probe), \
                 patch.object(rt_mod, "Lease", side_effect=track_lease), \
                 patch.object(rt_mod, "_post", return_value=None):
                rt_mod.main([
                    "--task", str(task_file),
                    "--out", str(out_file),
                    "--session", str(sess_dir),
                    "--cwd", str(root),
                    "--no-stream",
                ])
        finally:
            os.chdir(orig_cwd)
            for lease in created_leases:
                try:
                    lease.release()
                except Exception:
                    pass

        self.assertEqual(len(order), 1)
        _, acts_during_probe, timeout_used, neg_ttl = order[0]
        self.assertIn("run_config", acts_during_probe, "L1 run_config must be emitted before probe_limits runs")
        self.assertLessEqual(timeout_used, 4.0)
        self.assertEqual(neg_ttl, 900.0)


class ExternalCliSteerAndP2FixesTests(ConversationFixture, unittest.TestCase):
    """P1-9 (CLI steer + interrupt.json), P2-1 (final_text), P2-3 (chunking), P2-6 (_post/render), P1-11 (unbuffered)."""

    def setUp(self):
        super().setUp()
        _, thread = self.call("POST", body={"title": "CLI steer & hygiene"})
        self.sid = thread["id"]
        self.directory = self.sv._resolve_sid(self.sid)
        self.thread = W.registry()["threads"][self.sid]

    def _run_external_cli(self, rt_mod, fake_run_cli_turn, *, binding=None, trace_file=None,
                          execution_config=None, bound_thread=None, patch_post=True, extra_patches=()):
        out_file = self.directory / "out.md"
        args = SimpleNamespace(
            resume=str(self.directory),
            say="执行任务",
            task="",
            policy="workspace",
            force_lease=True,
            out=str(out_file),
            scope="",
            max_turns=0,
            contract="",
        )
        binding = binding or {"kind": "cli", "engine": "agy", "model": "gemini-4", "effort": ""}
        from loop import cli_engines as CE
        created_leases = []
        orig_lease = rt_mod.Lease

        def track_lease(*largs, **lkwargs):
            obj = orig_lease(*largs, **lkwargs)
            created_leases.append(obj)
            return obj

        stack = contextlib.ExitStack()
        try:
            stack.enter_context(patch.object(CE, "run_cli_turn", side_effect=fake_run_cli_turn))
            stack.enter_context(patch.object(S, "join", return_value=None))
            stack.enter_context(patch.object(rt_mod, "Lease", side_effect=track_lease))
            if patch_post:
                stack.enter_context(patch.object(rt_mod, "_post", return_value=None))
            for ctx in extra_patches:
                stack.enter_context(ctx)
            return rt_mod._execute_external_cli_engine(
                args,
                binding,
                task_p=None,
                trace=trace_file,
                resume_p=self.directory,
                session_p=None,
                task="",
                out=out_file,
                work_root=self.directory,
                bound_thread=self.thread if bound_thread is None else bound_thread,
                execution_config=execution_config,
            )
        finally:
            stack.close()
            for lease in created_leases:
                try:
                    lease.release()
                except Exception:
                    pass

    def test_steer_exits_retry_backoff_immediately_and_retires_interrupt_json(self):
        rt_mod = _load_module("modot_run_task_steer_retry", "bin/run-task.py")
        # Plant stale interrupt.json beforehand to confirm startup/exit retires it to interrupt.used.json.
        (self.directory / "interrupt.json").write_text(json.dumps({"note": "stale"}), encoding="utf-8")

        attempts = {"n": 0}

        def transient_then_steer(**kwargs):
            attempts["n"] += 1
            # Simulate user clicking default steer (after_turn=True, interrupt_model=False) right as retry backoff begins.
            def write_steer():
                time.sleep(0.15)
                control.request_stop(self.directory, why="步边界插话", after_turn=True, interrupt_model=False)
            threading.Thread(target=write_steer, daemon=True).start()
            return {"ok": False, "stopped": False, "code": "network", "error": "connection reset by peer", "text": ""}

        from loop import cli_engines as CE
        t0 = time.monotonic()
        with patch.object(CE, "classify_cli_transient_failure", return_value=(True, "network")):
            rc = self._run_external_cli(rt_mod, transient_then_steer)
        elapsed = time.monotonic() - t0

        self.assertEqual(rc, 1)
        self.assertEqual(attempts["n"], 1, "must NOT sleep 8s or retry old prompt after steer")
        self.assertLess(elapsed, 2.0)
        self.assertFalse((self.directory / "interrupt.json").exists())
        self.assertTrue((self.directory / "interrupt.used.json").exists())

    def test_steer_stops_at_completed_tool_step_boundary_without_killing_in_flight_tool(self):
        rt_mod = _load_module("modot_run_task_steer_step", "bin/run-task.py")
        observations = {}

        def fake_cli_with_tool(**kwargs):
            on_ir = kwargs["on_ir"]
            should_stop = kwargs["should_stop"]
            # Tool starts -> user sends steer (after_turn=True) -> tool MUST NOT be stopped mid-flight.
            on_ir({"type": "step", "stepId": "s1", "tool": "run_command", "state": "running", "title": "run"})
            control.request_stop(self.directory, why="等本步完成再插话", after_turn=True, interrupt_model=False)
            observations["during_tool"] = should_stop()
            # Tool completes -> step boundary reached -> should_stop MUST now return True!
            on_ir({"type": "step", "stepId": "s1", "tool": "run_command", "state": "completed", "ok": True, "detail": "done"})
            observations["after_tool"] = should_stop()
            return {"ok": False, "stopped": True, "code": "interrupted", "text": ""}

        self._run_external_cli(rt_mod, fake_cli_with_tool)
        self.assertFalse(observations["during_tool"], "steer must wait for in-flight tool to complete")
        self.assertTrue(observations["after_tool"], "steer must stop cleanly at completed tool-step boundary")

    def test_server_continue_skips_write_interrupt_for_external_cli_but_writes_for_native(self):
        # Set external CLI engine binding on thread.
        W.change_registry(
            lambda data: data["threads"][self.sid].__setitem__(
                "engineBinding", {"kind": "cli", "engine": "agy", "model": "gemini-4", "effort": ""}
            )
        )
        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_continue_unlocked", return_value=(200, {"runId": "r-cli"})):
            code, _ = server._continue(
                self.directory, "插话给 CLI", steering=True,
                execution_config={"crew": "l0", "purpose": "execute"},
            )
        self.assertEqual(code, 200)
        self.assertFalse((self.directory / "interrupt.json").exists(), "external CLI must not get orphan interrupt.json")

        # Switch back to native API -> steering DOES write interrupt.json.
        W.change_registry(lambda data: data["threads"][self.sid].pop("engineBinding", None))
        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_continue_unlocked", return_value=(200, {"runId": "r-api"})):
            code, _ = server._continue(
                self.directory, "插话给原生 API", steering=True,
                execution_config={"crew": "l0", "purpose": "execute"},
            )
        self.assertEqual(code, 200)
        self.assertTrue((self.directory / "interrupt.json").exists())

    def test_native_api_resume_consumes_and_injects_interrupt_json(self):
        rt_mod = _load_module("modot_run_task_native_intr", "bin/run-task.py")
        sess_dir = self.root / "native-resume-intr"
        sess_dir.mkdir(parents=True, exist_ok=True)
        out_file = sess_dir / "out.md"

        # Seed prior native session checkpoint + interrupt.json as produced by server._write_interrupt.
        prior_sess = Session(sess_dir)
        prior_sess.save(
            run_id="run-prev-1",
            status="paused",
            task="原始任务",
            cwd=str(sess_dir),
            msgs=[
                Msg("user", "原始任务").dump(),
                Msg("assistant", "先分析了一半").dump(),
            ],
        )
        (sess_dir / "interrupt.json").write_text(
            json.dumps({
                "at": "2026-12-25 11:00:00",
                "note": "改用方案 B",
                "runId": "run-prev-1",
                "said_tail": ["已分析核心入口模块"],
                "tools_tail": ["read_file(成)"],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

        captured_msgs: list[list[str]] = []

        class FakeNativeProvider:
            name = "fake-native"
            model = "fake-model"
            profile = "HARNESS"
            base_url = "https://api.example/v1"
            api_key = "k"
            model_capabilities = {"totalContextTokens": 131072, "maxOutputTokens": 4096}
            model_output_limit = 4096
            max_tokens = 4096
            supports_stream = False
            label = "fake-model"

            def chat(self, messages, tools, should_stop=None):
                captured_msgs.append([str(getattr(m, "content", "") or "") for m in messages])
                from loop.provider import Reply
                return Reply(text="收到插话，已按方案 B 完成。", finish_reason="stop")

        created_leases = []
        orig_lease = rt_mod.Lease

        def track_lease(*largs, **lkwargs):
            obj = orig_lease(*largs, **lkwargs)
            created_leases.append(obj)
            return obj

        orig_cwd = os.getcwd()
        try:
            with patch.object(rt_mod.PR, "chain_from_env", return_value=FakeNativeProvider()), \
                 patch("loop.limits.probe_limits", return_value=(131072, 4096)), \
                 patch.object(rt_mod, "Lease", side_effect=track_lease), \
                 patch.object(rt_mod, "_post", return_value=None):
                rc = rt_mod.main([
                    "--resume", str(sess_dir),
                    "--say", "改用方案 B",
                    "--out", str(out_file),
                    "--cwd", str(sess_dir),
                    "--no-stream",
                ])
        finally:
            os.chdir(orig_cwd)
            for lease in created_leases:
                try:
                    lease.release()
                except Exception:
                    pass

        self.assertEqual(rc, 0)
        self.assertTrue(captured_msgs, "native provider must have been invoked")
        joined = "\n".join(captured_msgs[0])
        self.assertIn("已分析核心入口模块", joined, "interrupt.json said_tail must be injected into native API messages")
        self.assertIn("read_file(成)", joined, "interrupt.json tools_tail must be injected into native API messages")
        self.assertFalse((sess_dir / "interrupt.json").exists(), "interrupt.json must be archived after native resume")
        self.assertTrue((sess_dir / "interrupt.used.json").exists(), "interrupt.used.json must exist after native resume")

    def test_agent_message_chunk_does_not_truncate_long_delta_and_atlas_receives_final_text(self):
        rt_mod = _load_module("modot_run_task_p2", "bin/run-task.py")
        long_delta = "A" * 2000 + "B" * 2000 + "C" * 500
        code_dir = self.root / "repo-sample"
        code_dir.mkdir(exist_ok=True)
        atlas_calls = []

        def fake_cli_long(**kwargs):
            kwargs["on_ir"]({"type": "message", "delta": True, "text": long_delta})
            return {
                "ok": True,
                "text": "最终总结正文",
                "turnChanges": [{"path": "foo.py", "added": 3, "removed": 1}],
                "diff": {"available": True, "filesChanged": 1, "added": 3, "removed": 1, "branch": "main", "head": "abc"},
                "usage": {},
                "metrics": {},
            }

        from loop import atlas_annotations, change_history, projects
        fake_scope = {"lastRun": "r0", "resources": [{"id": "res-code-1", "kind": "code", "path": str(code_dir)}]}
        with patch.object(projects, "scope", return_value=fake_scope), \
             patch.object(change_history, "record_external_cli_changes", return_value=None), \
             patch.object(atlas_annotations, "auto_record_git_turn_if_needed",
                          side_effect=lambda *a, **kw: atlas_calls.append(kw)):
            rc = self._run_external_cli(rt_mod, fake_cli_long)

        self.assertEqual(rc, 0)
        events = [
            json.loads(line)
            for line in (self.directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        msg_chunks = [e["text"] for e in events if e.get("act") == "agent_message_chunk"]
        self.assertEqual([len(c) for c in msg_chunks], [2000, 2000, 500])
        self.assertEqual("".join(msg_chunks), long_delta)
        self.assertEqual(len(atlas_calls), 1)
        self.assertEqual(atlas_calls[0]["final_text"], "最终总结正文")

        # Non-fatal Atlas exception is logged to stderr instead of silently swallowed.
        err_buf = io.StringIO()
        with patch.object(projects, "scope", return_value=fake_scope), \
             patch.object(change_history, "record_external_cli_changes", return_value=None), \
             patch.object(atlas_annotations, "auto_record_git_turn_if_needed", side_effect=RuntimeError("boom")), \
             patch.object(sys, "stderr", err_buf):
            self._run_external_cli(rt_mod, fake_cli_long)
        self.assertIn("boom", err_buf.getvalue())

    def test_post_skips_render_without_trace_and_skips_board_for_scoped_and_render_uses_data_root(self):
        rt_mod = _load_module("modot_run_task_post", "bin/run-task.py")
        sub_calls = []

        def fake_run(cmd, **kwargs):
            sub_calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with patch.object(subprocess, "run", side_effect=fake_run):
            # 1) External CLI / missing trace + managed desktop session -> neither render.py nor board.py runs!
            rt_mod._post(self.directory / "missing-trace.jsonl", self.directory, scoped_session=object())
            self.assertEqual(sub_calls, [])

            # 2) Existing trace + skip_render=True + managed session -> skips both.
            existing_trace = self.directory / "trace.jsonl"
            existing_trace.write_text('{"status":"success","actions":[]}\n', encoding="utf-8")
            rt_mod._post(existing_trace, self.directory, scoped_session=object(), skip_render=True)
            self.assertEqual(sub_calls, [])

            # 3) Existing trace + managed session -> runs render.py only, skips board.py.
            rt_mod._post(existing_trace, self.directory, scoped_session=object())
            self.assertEqual(len(sub_calls), 1)
            self.assertTrue(any("render.py" in str(x) for x in sub_calls[0]))

            # 4) Standalone CLI (scoped_session=None) + existing trace -> runs both render.py and board.py.
            sub_calls.clear()
            rt_mod._post(existing_trace, self.directory, scoped_session=None)
            self.assertEqual(len(sub_calls), 2)
            self.assertTrue(any("render.py" in str(x) for x in sub_calls[0]))
            self.assertTrue(any("board.py" in str(x) for x in sub_calls[1]))

        # bin/render.py uses paths.data_root() instead of read-only APP root.
        from loop import paths as _P
        with tempfile.TemporaryDirectory() as td, patch.object(_P, "data_root", return_value=Path(td)):
            render_mod = _load_module("modot_render_test", "bin/render.py")
            self.assertEqual(render_mod.ROOT.resolve(), Path(td).resolve())

    def test_unbuffered_env_and_line_buffering(self):
        captured_envs = []

        def fake_spawn(args, cwd=None, log=None, env=None, stdin=None):
            captured_envs.append(dict(env or {}))
            return SimpleNamespace(pid=os.getpid(), poll=lambda: None)

        with patch("loop.process_log.spawn", side_effect=fake_spawn), \
             patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server.RT, "register", return_value={"run_id": "run-u1"}):
            code, _ = server._start_unlocked("hello")
            self.assertEqual(code, 200)
            self.assertEqual(captured_envs[-1].get("PYTHONUNBUFFERED"), "1")

            from loop import agent_gateway
            with patch.object(agent_gateway, "environment", return_value={"HARNESS_AGENT_TOKEN": "tok"}), \
                 patch.object(agent_gateway, "bind", return_value=None):
                server._spawn_conversation(self.directory, ["python", "-V"], "workspace", {})
            self.assertEqual(captured_envs[-1].get("PYTHONUNBUFFERED"), "1")

        # Verify bin/run-task.py sets line_buffering=True in reconfigure().
        rt_src = (Path(__file__).resolve().parent.parent / "bin" / "run-task.py").read_text(encoding="utf-8")
        self.assertIn('sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)', rt_src)
        self.assertIn('sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)', rt_src)


class ServerShutdownPrewarmQueueAndCascadeTests(ConversationFixture, unittest.TestCase):
    """P1-10 (SIGTERM/lifecycle shutdown), Prewarm, P1-12/P2-2 (queue/recovery), P2-9 (stopChildren)."""

    def setUp(self):
        super().setUp()
        _, thread = self.call("POST", body={"title": "Queue & lifecycle"})
        self.sid = thread["id"]
        self.directory = self.sv._resolve_sid(self.sid)
        self.path = "/api/v2/conversations/threads/" + self.sid + "/send"

    def test_sigterm_handler_triggers_graceful_shutdown_and_lifecycle_shuts_down_warm_pool(self):
        # 1) _install_shutdown_signals invokes srv.shutdown() cleanly off-thread without deadlocking.
        class DummyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), DummyHandler)
        self.addCleanup(srv.server_close)
        serve_done = threading.Event()

        def serve():
            srv.serve_forever(poll_interval=0.02)
            serve_done.set()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        registered = []
        with patch.object(signal, "signal", side_effect=lambda s, h: registered.append((s, h))):
            installed, handler = server._install_shutdown_signals(srv)
        self.assertIn(signal.SIGTERM, installed)
        if hasattr(signal, "SIGBREAK"):
            self.assertIn(signal.SIGBREAK, installed)
        handler(signal.SIGTERM, None)
        self.assertTrue(serve_done.wait(2.0), "signal handler must exit serve_forever promptly")
        th.join(timeout=2.0)

        # 2) POST /api/v2/lifecycle invokes cli_warm_pool.shutdown_all().
        with patch.object(cli_warm_pool, "shutdown_all") as mock_shutdown:
            code, res = W.route("POST", "/api/v2/lifecycle", {}, {"confirm": True}, self.sv)
            self.assertEqual(code, 200, res)
            self.assertTrue(res.get("stopRequested"))
            mock_shutdown.assert_called_once()

    def test_cli_quota_prewarm_runs_after_delay_and_handles_errors_and_cancellation(self):
        called = threading.Event()
        seen_kwargs = {}

        def fake_summary(**kwargs):
            seen_kwargs.update(kwargs)
            called.set()
            return {}

        from loop import cli_engines
        with patch.object(cli_engines, "list_all_engines_summary", side_effect=fake_summary):
            t = server._start_cli_quota_prewarm(delay=0.03)
            self.assertTrue(t.daemon)
            self.assertTrue(called.wait(2.0))
            t.join(timeout=1.0)
        self.assertEqual(seen_kwargs, {"include_quota": True})

        # Errors are swallowed silently without raising.
        with patch.object(cli_engines, "list_all_engines_summary", side_effect=RuntimeError("probe fail")):
            t2 = server._start_cli_quota_prewarm(delay=0.01)
            t2.join(timeout=1.0)

        # Setting stop_event cancels before invocation.
        stop_ev = threading.Event()
        stop_ev.set()
        with patch.object(cli_engines, "list_all_engines_summary") as mock_sum:
            t3 = server._start_cli_quota_prewarm(delay=1.5, stop_event=stop_ev)
            t3.join(timeout=1.0)
            mock_sum.assert_not_called()

    def test_run_pending_defers_when_subtasks_still_blocking_and_caps_retries(self):
        req_id = "req-defer-subtask"
        operations.claim(self.root, req_id, self.path, {"text": "不要丢消息", "mode": "queued"})
        operations.finish(self.root, req_id, 200, {"queued": True}, "queued")
        server._save_pending(
            self.directory, "say",
            {"text": "不要丢消息", "crew": "l0", "_request_id": req_id,
             "execution_config": {"crew": "l0", "purpose": "execute"}},
            append=True,
        )

        # Simulate subtask still blocking on call 1, then cleared on call 2.
        blocking_states = [[{"id": "sub1", "state": "running"}], []]
        deferred_calls = []
        dispatched = []

        def fake_blocking(_d):
            return blocking_states[0] if blocking_states else []

        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_wait_subtasks_settled", return_value=None), \
             patch.object(server, "_blocking_subtasks", side_effect=fake_blocking), \
             patch.object(server, "_recover_one", side_effect=lambda d, **kw: deferred_calls.append((d, kw)) or True), \
             patch.object(server, "_continue_unlocked", side_effect=lambda d, txt, *a, **kw: (dispatched.append(txt), (200, {"runId": "r-ok"}))[1]):
            server._PENDING_SUBTASK_DEFERS.pop(self.sid, None)
            server._run_pending(self.directory)
            # Call 1 deferred WITHOUT consuming pending-after.json!
            self.assertEqual(len(deferred_calls), 1)
            self.assertGreater(deferred_calls[0][1].get("delay", 0), 0)
            self.assertTrue(operations.waiting_inputs(self.directory), "pending-after.json must NOT be consumed on defer")
            self.assertEqual(dispatched, [])

            # Subtask finishes before retry -> call 2 dispatches and succeeds 200.
            blocking_states.pop(0)
            server._run_pending(self.directory)
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(operations.get(self.root, req_id)["state"], "completed")

        # Bounded retry cap: once _PENDING_SUBTASK_MAX_DEFERS is reached, stops deferring and dispatches.
        req_id2 = "req-defer-cap"
        operations.claim(self.root, req_id2, self.path, {"text": "cap", "mode": "queued"})
        operations.finish(self.root, req_id2, 200, {"queued": True}, "queued")
        server._save_pending(
            self.directory, "say",
            {"text": "cap", "crew": "l0", "_request_id": req_id2,
             "execution_config": {"crew": "l0", "purpose": "execute"}},
            append=True,
        )
        deferred_calls.clear()
        with patch.object(server, "APP", self.root), \
             patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_resolve_sid", self.sv._resolve_sid), \
             patch.object(server, "_active_proc", return_value=None), \
             patch.object(server, "_wait_subtasks_settled", return_value=None), \
             patch.object(server, "_blocking_subtasks", return_value=[{"id": "stuck", "state": "running"}]), \
             patch.object(server, "_PENDING_SUBTASK_MAX_DEFERS", 2), \
             patch.object(server, "_recover_one", side_effect=lambda d, **kw: deferred_calls.append(d) or True), \
             patch.object(server, "_dispatch_pending", side_effect=lambda d, rec: dispatched.append("exhausted")):
            server._PENDING_SUBTASK_DEFERS.pop(self.sid, None)
            server._run_pending(self.directory)
            server._run_pending(self.directory)
            self.assertEqual(len(deferred_calls), 2)
            server._run_pending(self.directory)
            self.assertIn("exhausted", dispatched)

    def test_send_returns_409_pending_unknown_for_orphan_claimed_when_idle(self):
        # Plant unconfirmed orphan pending-after.claimed.json (no .result.json, no waiting_inputs, proc is None).
        W.atomic_json(
            self.directory / server.PENDING_CLAIMED,
            {"version": 1, "kind": "say", "request": {"text": "old", "_request_id": "op-orphan"},
             "dispatcher": {"pid": 999999, "identity": "dead-proc"}},
        )
        self.sv._active_proc = lambda _: None
        self.sv.PENDING_CLAIMED = server.PENDING_CLAIMED
        self.sv.PENDING_RESULT = server.PENDING_RESULT
        code, res = self.call("POST", f"/{self.sid}/send", {"text": "新消息"})
        self.assertEqual(code, 409, res)
        self.assertEqual(res.get("code"), "pending_unknown")

    def test_recover_pending_preserves_finalized_ops_and_cleans_published_files(self):
        old_id = "op-final-keep"
        operations.claim(self.root, old_id, self.path, {"text": "done"})
        operations.finish(self.root, old_id, 200, {"ok": True, "out": {"runId": "r-old"}}, "completed")
        before = operations.get(self.root, old_id)

        W.atomic_json(
            self.directory / server.PENDING_CLAIMED,
            {"version": 1, "kind": "say", "request": {"text": "done", "_request_id": old_id}},
        )
        W.atomic_json(
            self.directory / server.PENDING_RESULT,
            {"ok": True, "code": 200, "out": {"runId": "r-old"}},
        )
        time.sleep(0.05)

        with patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_recover_one", return_value=True):
            server._recover_pending()

        after = operations.get(self.root, old_id)
        self.assertEqual(after["updated"], before["updated"], "restart must not mutate finalized op timestamp")
        self.assertFalse((self.directory / server.PENDING_CLAIMED).exists(), "published claimed file must be cleaned")
        self.assertFalse((self.directory / server.PENDING_RESULT).exists(), "published result file must be cleaned")

        # Queued op with result file IS published and then cleaned up.
        queued_id = "op-queued-publish"
        operations.claim(self.root, queued_id, self.path, {"text": "queued"})
        operations.finish(self.root, queued_id, 200, {"queued": True}, "queued")
        W.atomic_json(
            self.directory / server.PENDING_CLAIMED,
            {"version": 1, "kind": "say", "request": {"text": "queued", "_request_id": queued_id}},
        )
        W.atomic_json(
            self.directory / server.PENDING_RESULT,
            {"ok": True, "code": 200, "out": {"runId": "r-new"}},
        )
        with patch.object(server, "ROOT", self.root), \
             patch.object(server, "RUNS", self.root), \
             patch.object(server, "_recover_one", return_value=True):
            server._recover_pending()

        self.assertEqual(operations.get(self.root, queued_id)["state"], "completed")
        self.assertFalse((self.directory / server.PENDING_CLAIMED).exists())
        self.assertFalse((self.directory / server.PENDING_RESULT).exists())

    def test_stop_and_archive_cascade_stop_children_opt_in(self):
        _, child_hf = self.call("POST", body={"title": "Handoff child"})
        _, child_fk = self.call("POST", body={"title": "Fork child"})
        _, grandchild = self.call("POST", body={"title": "Grandchild"})
        _, idle_child = self.call("POST", body={"title": "Idle child"})

        hf_id, fk_id, gc_id, idle_id = child_hf["id"], child_fk["id"], grandchild["id"], idle_child["id"]
        W.change_registry(lambda data: (
            data["threads"][hf_id].__setitem__("handoffFrom", {"conversationId": self.sid}),
            data["threads"][fk_id].__setitem__("forkOf", {"conversationId": self.sid}),
            data["threads"][gc_id].__setitem__("handoffFrom", {"conversationId": hf_id}),
            data["threads"][idle_id].__setitem__("handoffFrom", {"conversationId": self.sid}),
        ))

        active_ids = {hf_id, fk_id, gc_id}
        for cid in active_ids:
            cd = self.sv._resolve_sid(cid)
            W.atomic_json(cd / "runtime.json", {
                "run_id": f"run-{cid}", "pid": os.getpid(), "identity": W.RT.identity(os.getpid()),
                "state": "running", "phase": "running",
            })

        # 1) Default stop (stopChildren omitted) does NOT stop handoff/fork children.
        with patch.object(cli_warm_pool, "abort_conversation_everywhere"):
            code, res = self.call("POST", f"/{self.sid}/stop", {})
        self.assertEqual(code, 200, res)
        self.assertNotIn("stoppedChildren", res)
        for cid in active_ids:
            self.assertFalse(control.path(self.sv._resolve_sid(cid)).exists())

        # 2) stop with stopChildren=True stops all active handoffFrom/forkOf descendants, skips idle child.
        aborted = []
        with patch.object(cli_warm_pool, "abort_conversation_everywhere", side_effect=aborted.append):
            code, res = self.call("POST", f"/{self.sid}/stop", {"stopChildren": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(set(res.get("stoppedChildren") or []), active_ids)
        for cid in active_ids:
            self.assertTrue(control.path(self.sv._resolve_sid(cid)).exists())
            self.assertIn(cid, aborted)
        self.assertFalse(control.path(self.sv._resolve_sid(idle_id)).exists())

        # Clean child control files and test archive with stopChildren=True.
        for cid in active_ids:
            control.clear(self.sv._resolve_sid(cid))
        aborted.clear()
        with patch.object(cli_warm_pool, "abort_conversation_everywhere", side_effect=aborted.append), \
             patch.object(cli_warm_pool, "close_conversation_everywhere"):
            code, res = self.call("POST", f"/{self.sid}/archive", {"archived": True, "stopChildren": True})
        self.assertEqual(code, 200, res)
        self.assertEqual(set(res.get("stoppedChildren") or []), active_ids)
        for cid in active_ids:
            self.assertTrue(control.path(self.sv._resolve_sid(cid)).exists())


if __name__ == "__main__":
    unittest.main()
