"""Comprehensive unit and real-HTTP SSE/callback/host-context tests for M4-1."""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bin import server as sv
from loop import outbound_events as OE, permissions, runtime as RT, workbench


def _http_json(
    method: str,
    url: str,
    *,
    token: str = "",
    body: dict | list | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    req_headers: dict[str, str] = dict(headers or {})
    if token:
        req_headers["X-Harness-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw}
        return int(err.code), parsed


class _SSEClient:
    """Real streaming HTTP SSE reader over http.client."""

    def __init__(
        self,
        host: str,
        port: int,
        path: str,
        *,
        token: str = "",
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ):
        self.conn = http.client.HTTPConnection(host, port, timeout=timeout)
        req_headers: dict[str, str] = dict(headers or {})
        if token:
            req_headers["X-Harness-Token"] = token
        self.conn.request("GET", path, headers=req_headers)
        self.resp = self.conn.getresponse()

    @property
    def status(self) -> int:
        return int(self.resp.status)

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self.resp.getheader(name, default)

    def read_frame(self, *, include_comments: bool = False) -> dict | None:
        """Read one SSE frame (`{"id", "event", "data", "json"}` or `{"comment"}`) until EOF."""
        ev_id = None
        ev_type = None
        data_lines: list[str] = []
        comments: list[str] = []

        while True:
            raw = self.resp.readline()
            if not raw:
                if ev_id is not None or ev_type is not None or data_lines:
                    break
                return None
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            if line == "":
                if ev_id is not None or ev_type is not None or data_lines:
                    break
                if include_comments and comments:
                    return {"comment": "\n".join(comments)}
                comments.clear()
                continue
            if line.startswith(":"):
                comments.append(line[1:].strip())
                continue
            if ":" in line:
                field, value = line.split(":", 1)
                if value.startswith(" "):
                    value = value[1:]
            else:
                field, value = line, ""
            if field == "id":
                ev_id = value
            elif field == "event":
                ev_type = value
            elif field == "data":
                data_lines.append(value)

        data_str = "\n".join(data_lines)
        return {
            "id": ev_id,
            "event": ev_type,
            "data": data_str,
            "json": json.loads(data_str) if data_str else None,
        }

    def close(self) -> None:
        try:
            self.resp.close()
        except Exception:
            pass
        try:
            self.conn.close()
        except Exception:
            pass


class OutboundEventBusUnitTests(unittest.TestCase):
    def setUp(self):
        self.bus = OE.OutboundEventBus(max_buffer=50, callback_timeout=0.5)
        self.addCleanup(self.bus.shutdown)

    def test_monotonic_ids_redaction_and_sse_formatting(self):
        synthetic_sk = "sk" + "-test-1234567890abcdefghij"
        synthetic_gh = "ghp" + "_test1234567890abcdefghij"
        ev1 = self.bus.publish(
            "approval.requested",
            session_id="sess-1",
            run_id="run-1",
            payload={
                "tool": "shell",
                "api_key": "should-be-masked",
                "authorization": "Bearer super-secret-placeholder",
                "note": f"leaked {synthetic_sk} and {synthetic_gh} and https://alice:pass123@example.invalid/x",
                "safe": "visible-value",
            },
        )
        ev2 = self.bus.publish("run.completed", session_id="sess-1", run_id="run-1", payload={"exitCode": 0})
        self.assertEqual(ev1["id"], 1)
        self.assertEqual(ev2["id"], 2)
        self.assertGreater(ev1["ts"], 0)
        self.assertEqual(ev1["sessionId"], "sess-1")
        self.assertEqual(ev1["runId"], "run-1")
        self.assertEqual(ev1["payload"]["safe"], "visible-value")
        self.assertEqual(ev1["payload"]["api_key"], "[REDACTED]")
        self.assertEqual(ev1["payload"]["authorization"], "[REDACTED]")
        self.assertNotIn(synthetic_sk, ev1["payload"]["note"])
        self.assertNotIn(synthetic_gh, ev1["payload"]["note"])
        self.assertNotIn("alice:pass123", ev1["payload"]["note"])

        wire = OE.format_sse_event(ev1).decode("utf-8")
        self.assertTrue(wire.startswith("id: 1\nevent: approval.requested\ndata: "))
        self.assertTrue(wire.endswith("\n\n"))
        self.assertEqual(OE.format_sse_keepalive(), b": keepalive\n\n")

        with self.assertRaises(OE.OutboundEventError):
            self.bus.publish("bad event\ninjection")

    def test_bounded_ring_buffer_replay_and_filters(self):
        small_bus = OE.OutboundEventBus(max_buffer=5)
        self.addCleanup(small_bus.shutdown)

        for i in range(1, 13):
            small_bus.publish(
                "run.started" if i % 2 else "run.completed",
                session_id="sA" if i % 3 else "sB",
                payload={"n": i},
            )

        # Ring holds only IDs 8..12.
        with small_bus.subscribe(last_event_id=0) as sub_all:
            got = [sub_all.next(timeout=0.1)[1]["id"] for _ in range(5)]
            self.assertEqual(got, [8, 9, 10, 11, 12])
            self.assertEqual(sub_all.next(timeout=0.05)[0], "timeout")

        # Filter by sessionId + types + last_event_id.
        with small_bus.subscribe(last_event_id=8, session_id="sA", types=["run.completed"]) as sub_filt:
            ev = sub_filt.next(timeout=0.1)[1]
            self.assertEqual(ev["id"], 10)
            self.assertEqual(sub_filt.next(timeout=0.05)[0], "timeout")
            # Live event matching filter arrives; non-matching does not.
            small_bus.publish("run.completed", session_id="sB", payload={"n": 13})
            small_bus.publish("run.started", session_id="sA", payload={"n": 14})
            small_bus.publish("run.completed", session_id="sA", payload={"n": 15})
            live = sub_filt.next(timeout=0.2)[1]
            self.assertEqual(live["id"], 15)

        # last_event_id=None streams live only (no historical replay).
        with small_bus.subscribe(last_event_id=None) as sub_live:
            self.assertEqual(sub_live.next(timeout=0.05)[0], "timeout")

    def test_concurrent_publish_and_reconnect_zero_gaps_zero_duplicates(self):
        total = 200
        bus = OE.OutboundEventBus(max_buffer=500, subscriber_queue_size=500)
        self.addCleanup(bus.shutdown)

        for i in range(50):
            bus.publish("artifact.created", session_id="s-conc", payload={"idx": i})

        stop_pub = threading.Event()

        def publisher():
            for i in range(50, total):
                bus.publish("artifact.created", session_id="s-conc", payload={"idx": i})
                if i % 10 == 0:
                    time.sleep(0.001)
            stop_pub.set()

        t = threading.Thread(target=publisher, daemon=True)
        t.start()
        time.sleep(0.002)
        with bus.subscribe(last_event_id=10, session_id="s-conc") as sub:
            seen: list[int] = []
            deadline = time.monotonic() + 5.0
            while len(seen) < (total - 10) and time.monotonic() < deadline:
                kind, ev = sub.next(timeout=0.2)
                if kind == "event" and ev is not None:
                    seen.append(ev["id"])
        t.join(timeout=3.0)
        self.assertEqual(seen, list(range(11, total + 1)))

    def test_overflow_recovers_pending_approvals_from_ring(self):
        bus = OE.OutboundEventBus(max_buffer=50, subscriber_queue_size=16)
        self.addCleanup(bus.shutdown)
        with bus.subscribe(last_event_id=0, session_id="slow") as sub:
            for i in range(24):
                bus.publish("approval.requested", session_id="slow")
            got = [sub.next(timeout=0.01)[1] for _ in range(24)]
            self.assertEqual([e["id"] if e else None for e in got], list(range(1, 25)))
            bus.publish("run.completed", session_id="other")
            bus.publish("run.completed", session_id="slow")
            self.assertEqual(sub.next(timeout=0.1)[1]["id"], 26)

    def test_callback_uses_only_the_checked_resolution_at_delivery(self):
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.server.received_host = self.headers["Host"]
                self.send_response(204)
                self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as srv:
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            cb = self.bus.register_callback(f"http://localhost:{port}/notify")
            checked = socket.getaddrinfo("127.0.0.1", port, type=socket.SOCK_STREAM)
            resolve = socket.getaddrinfo
            lookups = []

            def one_resolution(host, *args, **kwargs):
                if host != "localhost":
                    return resolve(host, *args, **kwargs)
                lookups.append(host)
                if len(lookups) > 1:
                    raise socket.gaierror("the checked answer is no longer available")
                return checked

            try:
                with patch.object(socket, "getaddrinfo", side_effect=one_resolution):
                    self.bus._deliver_one(cb, {"id": 1, "type": "run.started"})
                self.assertEqual(lookups, ["localhost"])
                self.assertEqual(srv.received_host, f"localhost:{port}")
                self.assertEqual(self.bus.get_callback(cb["id"])["lastStatus"], 204)
            finally:
                srv.shutdown()
                t.join(2)

    def test_host_context_does_not_follow_redirected_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp) / "data"
            other = Path(temp) / "other"
            data.mkdir()
            other.mkdir()
            link = data / "host-context"
            if sys.platform == "win32":
                import _winapi
                _winapi.CreateJunction(str(other), str(link))
            else:
                link.symlink_to(other, target_is_directory=True)
            with self.assertRaises(OE.OutboundEventError):
                OE.set_host_context("session", {"selection": "abc"}, data_root=data)
            self.assertEqual(list(other.iterdir()), [])

    def test_loopback_callback_url_validator_matrix_and_dns_rebinding(self):
        valid_urls = [
            "http://127.0.0.1:9999/hook",
            "https://127.0.0.1:8443/hook?token_hint=ok",
            "http://127.0.0.2:8080/cb",
            "http://[::1]:9999/hook",
            "http://localhost:9999/hook",
        ]
        for url in valid_urls:
            with self.subTest(valid=url):
                self.assertEqual(OE.validate_loopback_callback_url(url), url)

        invalid_urls = [
            "",
            "   ",
            "http://example.com/hook",
            "https://api.example.org/webhook",
            "http://192.168.1.10/hook",
            "http://10.0.0.5:8080/hook",
            "http://172.16.0.10:8080/hook",
            "http://169.254.169.254/latest/meta-data",
            "http://0.0.0.0:9999/hook",
            "http://[::]:9999/hook",
            "http://[::ffff:192.168.1.1]:9999/hook",
            "http://[::ffff:169.254.169.254]:9999/hook",
            "http://[::ffff:0.0.0.0]:9999/hook",
            "file:///etc/passwd",
            "ftp://127.0.0.1/hook",
            "javascript:alert(1)",
            "http://user:pass@127.0.0.1:9999/hook",
            "http://user@127.0.0.1:9999/hook",
            "http://@127.0.0.1:9999/hook",
            "http://2130706433:9999/hook",
            "http://0x7f000001:9999/hook",
            "http://127.1:9999/hook",
            "http://127.0.0.1.nip.io/hook",
            "http://127.0.0.1:9999/hook#fragment",
            "http://127.0.0.1:0/hook",
            "http://127.0.0.1:9999/hook\nX-Inject: 1",
        ]
        for url in invalid_urls:
            with self.subTest(invalid=url):
                with self.assertRaises(OE.CallbackValidationError) as ctx:
                    OE.validate_loopback_callback_url(url)
                self.assertEqual(ctx.exception.code, "non_loopback_callback_rejected")

        # DNS rebinding / hosts poisoning: localhost resolving to LAN IP MUST be rejected.
        fake_non_loopback = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.1.50", 9999)),
        ]
        with patch.object(OE.socket, "getaddrinfo", return_value=fake_non_loopback):
            with self.assertRaises(OE.CallbackValidationError) as ctx:
                OE.validate_loopback_callback_url("http://localhost:9999/hook")
            self.assertEqual(ctx.exception.code, "non_loopback_callback_rejected")

        # Mixed loopback + non-loopback resolution MUST also be rejected.
        fake_mixed = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9999)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.9", 9999)),
        ]
        with patch.object(OE.socket, "getaddrinfo", return_value=fake_mixed):
            with self.assertRaises(OE.CallbackValidationError):
                OE.validate_loopback_callback_url("http://localhost:9999/hook")

    def test_callback_dispatcher_nonblocking_and_forbids_redirects(self):
        # Slow / redirect callback server on loopback.
        redirect_hits: list[str] = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                if length:
                    self.rfile.read(length)
                redirect_hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest")
                self.end_headers()

            def log_message(self, *args):
                return

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        t = threading.Thread(target=hook_srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(hook_srv.server_close)
        self.addCleanup(hook_srv.shutdown)
        port = hook_srv.server_address[1]

        cb = self.bus.register_callback(f"http://127.0.0.1:{port}/redir")
        t0 = time.perf_counter()
        for idx in range(10):
            self.bus.publish("run.started", session_id="s-fast", payload={"idx": idx})
        publish_elapsed = time.perf_counter() - t0
        self.assertLess(publish_elapsed, 0.25, "publish() stalled on callbacks")

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            cur = self.bus.get_callback(cb["id"])
            if cur and cur["failedCount"] >= 1:
                break
            time.sleep(0.02)
        cur = self.bus.get_callback(cb["id"])
        self.assertIsNotNone(cur)
        self.assertGreaterEqual(cur["failedCount"], 1)
        self.assertEqual(cur["deliveredCount"], 0)
        self.assertGreaterEqual(len(redirect_hits), 1)

    def test_host_context_unit_persistence_merge_and_traversal_guards(self):
        with tempfile.TemporaryDirectory(prefix="modot-m4-1-hc-") as tmp:
            root = Path(tmp)
            empty = OE.get_host_context("sess-alpha", data_root=root)
            self.assertFalse(empty["exists"])
            self.assertEqual(empty["context"], {})
            self.assertEqual(empty["entries"], [])

            saved = OE.set_host_context(
                "sess-alpha",
                {"workspaceTab": "editor", "line": 12},
                data_root=root,
            )
            self.assertTrue(saved["exists"])
            self.assertEqual(saved["revision"], 1)
            expected_file = root / "host-context" / "sess-alpha.json"
            self.assertTrue(expected_file.is_file())

            merged = OE.set_host_context(
                "sess-alpha",
                {"context": {"line": 42, "col": 7}, "merge": True},
                data_root=root,
            )
            self.assertEqual(merged["revision"], 2)
            self.assertEqual(merged["context"], {"workspaceTab": "editor", "line": 42, "col": 7})

            with_entries = OE.set_host_context(
                "sess-alpha",
                [{"key": "selection", "value": "main()"}],
                data_root=root,
            )
            self.assertEqual(with_entries["entries"], [{"key": "selection", "value": "main()"}])

            cleared = OE.clear_host_context("sess-alpha", data_root=root)
            self.assertTrue(cleared["cleared"])
            self.assertFalse(expected_file.exists())

            for bad_sid in ("", ".", "..", "../escape", "a/b", "a\\b", "bad..id", "bad id"):
                with self.subTest(bad_sid=bad_sid):
                    with self.assertRaises(OE.OutboundEventError):
                        OE.set_host_context(bad_sid, {"x": 1}, data_root=root)


class OutboundEventsRealHTTPIntegrationTests(unittest.TestCase):
    """Real ephemeral localhost WorkbenchHTTPServer integration tests for M4-1."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="modot-m4-1-http-")
        self.addCleanup(self.tmp.cleanup)
        self.data_root = Path(self.tmp.name).resolve()

        self._prev_token = sv.TOKEN
        self._prev_env_data = os.environ.get("HARNESS_DATA")
        self._prev_procs = dict(sv.PROCS)
        sv.PROCS.clear()

        OE.get_event_bus().reset()
        OE.reset_approval_bridge()

        sv._bind_data_dir(self.data_root)
        self.token = "test-m4-1-token-0123456789"
        sv.TOKEN = self.token

        self.srv = sv.WorkbenchHTTPServer(("127.0.0.1", 0), sv.H)
        self.srv._shutting_down = False
        self.port = int(self.srv.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.srv_thread.start()

        self.addCleanup(self._teardown_server)

    def _teardown_server(self):
        self.srv._shutting_down = True
        OE.get_event_bus().shutdown(timeout=1.5)
        try:
            self.srv.shutdown()
        except Exception:
            pass
        try:
            self.srv.server_close()
        except Exception:
            pass
        self.srv_thread.join(timeout=3.0)
        OE.get_event_bus().reset()
        OE.reset_approval_bridge()
        sv.PROCS.clear()
        sv.PROCS.update(self._prev_procs)
        sv.TOKEN = self._prev_token
        if self._prev_env_data is None:
            os.environ.pop("HARNESS_DATA", None)
            sv._bind_data_dir(sv.APP)
        else:
            sv._bind_data_dir(self._prev_env_data)

    def test_auth_required_for_all_m4_1_endpoints(self):
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/events/stream")[0], 401)
        self.assertEqual(_http_json("GET", f"{self.base_url}/api/v2/events/callbacks")[0], 401)
        self.assertEqual(
            _http_json("POST", f"{self.base_url}/api/v2/events/callbacks", body={"url": "http://127.0.0.1:9999/h"})[0],
            401,
        )
        self.assertEqual(_http_json("DELETE", f"{self.base_url}/api/v2/events/callbacks/cb_1")[0], 401)
        self.assertEqual(
            _http_json("GET", f"{self.base_url}/api/v2/conversations/threads/sess-auth/host-context")[0],
            401,
        )
        self.assertEqual(
            _http_json(
                "PUT",
                f"{self.base_url}/api/v2/conversations/threads/sess-auth/host-context",
                body={"k": "v"},
            )[0],
            401,
        )
        self.assertEqual(
            _http_json("DELETE", f"{self.base_url}/api/v2/conversations/threads/sess-auth/host-context")[0],
            401,
        )

    def test_sse_live_approval_delivery_subsecond_and_last_event_id_replay(self):
        # 1. Live SSE stream: connect -> publish approval.requested -> receive in < 1.0s.
        client = _SSEClient(
            "127.0.0.1",
            self.port,
            "/api/v2/events/stream?sessionId=sess-sse-1",
            token=self.token,
            timeout=5.0,
        )
        self.addCleanup(client.close)
        self.assertEqual(client.status, 200)
        self.assertIn("text/event-stream", client.getheader("Content-Type", ""))
        self.assertIn("no-cache", client.getheader("Cache-Control", ""))

        t0 = time.perf_counter()
        published = OE.publish(
            "approval.requested",
            session_id="sess-sse-1",
            run_id="run-live-1",
            payload={"requestId": "req-live-1", "tool": "host-shell", "secret": "hidden-value"},
        )
        frame = client.read_frame()
        latency_sec = time.perf_counter() - t0

        self.assertIsNotNone(frame)
        self.assertLess(latency_sec, 1.0, f"SSE delivery latency too high: {latency_sec:.3f}s")
        self.assertEqual(frame["id"], str(published["id"]))
        self.assertEqual(frame["event"], "approval.requested")
        self.assertEqual(frame["json"]["id"], published["id"])
        self.assertEqual(frame["json"]["type"], "approval.requested")
        self.assertEqual(frame["json"]["sessionId"], "sess-sse-1")
        self.assertEqual(frame["json"]["runId"], "run-live-1")
        self.assertEqual(frame["json"]["payload"]["requestId"], "req-live-1")
        self.assertEqual(frame["json"]["payload"]["secret"], "[REDACTED]")

        # 2. Disconnect SSE client cleanly.
        last_seen_id = int(frame["id"])
        client.close()

        # Wait briefly for server handler to observe disconnect and unsubscribe.
        deadline = time.monotonic() + 2.0
        while OE.get_event_bus().subscriber_count() > 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(OE.get_event_bus().subscriber_count(), 0)

        # 3. Publish 3 events while disconnected (+ 1 unrelated session event that must be filtered out).
        e1 = OE.publish("run.started", session_id="sess-sse-1", run_id="run-2", payload={"step": 1})
        OE.publish("run.started", session_id="sess-other", run_id="run-other", payload={"step": 99})
        e2 = OE.publish("artifact.created", session_id="sess-sse-1", run_id="run-2", payload={"artifactId": "art-1"})
        e3 = OE.publish("run.completed", session_id="sess-sse-1", run_id="run-2", payload={"exitCode": 0})

        # 4. Reconnect with Last-Event-ID HTTP header -> assert exact 3 missed events replayed with 0 loss & 0 dups.
        client2 = _SSEClient(
            "127.0.0.1",
            self.port,
            "/api/v2/events/stream?sessionId=sess-sse-1",
            token=self.token,
            headers={"Last-Event-ID": str(last_seen_id)},
            timeout=5.0,
        )
        self.addCleanup(client2.close)
        self.assertEqual(client2.status, 200)

        replayed = [client2.read_frame(), client2.read_frame(), client2.read_frame()]
        self.assertEqual(
            [(f["id"], f["event"]) for f in replayed],
            [
                (str(e1["id"]), "run.started"),
                (str(e2["id"]), "artifact.created"),
                (str(e3["id"]), "run.completed"),
            ],
        )

        # 5. Live event after replay arrives seamlessly with zero duplicates.
        e4 = OE.publish("run.failed", session_id="sess-sse-1", run_id="run-3", payload={"exitCode": 1})
        live_after = client2.read_frame()
        self.assertEqual(live_after["id"], str(e4["id"]))
        self.assertEqual(live_after["event"], "run.failed")
        client2.close()

        # Invalid Last-Event-ID returns 400 JSON.
        bad_code, bad_body = _http_json(
            "GET",
            f"{self.base_url}/api/v2/events/stream?lastEventId=notanint",
            token=self.token,
        )
        self.assertEqual(bad_code, 400)
        self.assertEqual(bad_body.get("errorCode"), "invalid_last_event_id")

    def test_sse_keepalive_and_clean_server_shutdown_unblocks_stream(self):
        client = _SSEClient(
            "127.0.0.1",
            self.port,
            "/api/v2/events/stream?keepalive=0.12",
            token=self.token,
            timeout=3.0,
        )
        self.addCleanup(client.close)
        self.assertEqual(client.status, 200)
        ka = client.read_frame(include_comments=True)
        self.assertEqual(ka, {"comment": "keepalive"})

        # Trigger subscriber shutdown signal (as during graceful server shutdown) -> EOF promptly.
        self.srv._shutting_down = True
        OE.get_event_bus().close_subscribers()
        eof = client.read_frame(include_comments=True)
        self.assertIsNone(eof)
        self.assertEqual(OE.get_event_bus().subscriber_count(), 0)

    def test_callbacks_loopback_delivery_hmac_and_non_loopback_rejection(self):
        received: list[dict] = []
        recv_event = threading.Event()

        class HookHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length)
                received.append({
                    "path": self.path,
                    "raw": raw,
                    "json": json.loads(raw.decode("utf-8")),
                    "signature": self.headers.get("X-Modot-Signature"),
                    "event_id": self.headers.get("X-Modot-Event-Id"),
                    "event_type": self.headers.get("X-Modot-Event-Type"),
                    "callback_id": self.headers.get("X-Modot-Callback-Id"),
                })
                recv_event.set()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *args):
                return

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        hook_thread = threading.Thread(target=hook_srv.serve_forever, daemon=True)
        hook_thread.start()
        self.addCleanup(hook_srv.server_close)
        self.addCleanup(hook_srv.shutdown)
        hook_port = hook_srv.server_address[1]

        # 1. Register valid loopback callback with HMAC secret & type filter.
        cb_secret = "unit-test-hmac-secret-key"
        code, reg = _http_json(
            "POST",
            f"{self.base_url}/api/v2/events/callbacks",
            token=self.token,
            body={
                "url": f"http://127.0.0.1:{hook_port}/hook",
                "types": ["approval.requested", "artifact.created"],
                "sessionId": "sess-cb-1",
                "secret": cb_secret,
            },
        )
        self.assertEqual(code, 201, reg)
        self.assertTrue(reg["ok"])
        cb = reg["callback"]
        self.assertTrue(cb["hasSecret"])
        self.assertNotIn("secret", cb)

        # Listing callbacks returns public metadata only (no secret leak).
        code_list, listed = _http_json("GET", f"{self.base_url}/api/v2/events/callbacks", token=self.token)
        self.assertEqual(code_list, 200)
        self.assertEqual(len(listed["callbacks"]), 1)
        self.assertNotIn("secret", listed["callbacks"][0])

        # Publish non-matching event (filtered out) then matching event.
        OE.publish("run.started", session_id="sess-cb-1", payload={"skip": True})
        OE.publish("approval.requested", session_id="sess-cb-other", payload={"skip": True})
        ev = OE.publish(
            "approval.requested",
            session_id="sess-cb-1",
            run_id="run-cb-1",
            payload={"requestId": "req-cb-1"},
        )
        self.assertTrue(recv_event.wait(timeout=3.0), "Callback did not receive event within timeout")
        self.assertEqual(len(received), 1)
        hit = received[0]
        self.assertEqual(hit["path"], "/hook")
        self.assertEqual(hit["event_id"], str(ev["id"]))
        self.assertEqual(hit["event_type"], "approval.requested")
        self.assertEqual(hit["callback_id"], cb["id"])
        self.assertEqual(hit["json"]["payload"]["requestId"], "req-cb-1")
        self.assertTrue(
            OE.verify_callback_signature(cb_secret, hit["raw"], hit["signature"]),
            f"Invalid HMAC signature: {hit['signature']!r}",
        )
        self.assertFalse(OE.verify_callback_signature("wrong-secret", hit["raw"], hit["signature"]))

        # 2. Reject EVERY forbidden non-loopback / credentialed / non-http callback URL with 400.
        forbidden_urls = [
            "http://example.com/hook",
            "http://192.168.1.10/hook",
            "http://169.254.169.254/latest",
            "http://0.0.0.0:9999/hook",
            "http://[::]:9999/hook",
            "file:///etc/passwd",
            "http://user:pass@127.0.0.1:9999/hook",
        ]
        for bad_url in forbidden_urls:
            with self.subTest(bad_url=bad_url):
                rej_code, rej_body = _http_json(
                    "POST",
                    f"{self.base_url}/api/v2/events/callbacks",
                    token=self.token,
                    body={"url": bad_url},
                )
                self.assertEqual(rej_code, 400, rej_body)
                self.assertEqual(rej_body.get("errorCode"), "non_loopback_callback_rejected")

        # 3. Delete callback cleanly.
        del_code, del_body = _http_json(
            "DELETE",
            f"{self.base_url}/api/v2/events/callbacks/{cb['id']}",
            token=self.token,
        )
        self.assertEqual(del_code, 200, del_body)
        self.assertTrue(del_body["deleted"])
        self.assertEqual(
            _http_json("GET", f"{self.base_url}/api/v2/events/callbacks", token=self.token)[1]["callbacks"],
            [],
        )

    def test_host_context_api_persists_outside_chat_transcript(self):
        # Create a real conversation thread via existing /api/v2/conversations/threads.
        c_create, thread = _http_json(
            "POST",
            f"{self.base_url}/api/v2/conversations/threads",
            token=self.token,
            body={"title": "Host Context Isolation Test"},
        )
        self.assertEqual(c_create, 200, thread)
        cid = thread["id"]
        conv_dir = sv._resolve_sid(cid)
        self.assertIsNotNone(conv_dir)

        # Subscribe to host_context.updated events.
        sub = OE.subscribe(session_id=cid, types=["host_context.updated"])
        self.addCleanup(sub.close)

        # Initially empty.
        c0, slot0 = _http_json(
            "GET",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/host-context",
            token=self.token,
        )
        self.assertEqual(c0, 200)
        self.assertFalse(slot0["exists"])
        self.assertEqual(slot0["context"], {})

        # PUT structured host-context.
        payload = {
            "activeDocument": "src/dashboard.tsx",
            "cursor": {"line": 88, "column": 14},
            "hostFlags": ["embedded", "readonly-preview"],
        }
        c_put, slot1 = _http_json(
            "PUT",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/host-context",
            token=self.token,
            body=payload,
        )
        self.assertEqual(c_put, 200, slot1)
        self.assertTrue(slot1["exists"])
        self.assertEqual(slot1["revision"], 1)
        self.assertEqual(slot1["context"], payload)

        # Persisted under <data_root>/host-context/<cid>.json and readable across requests.
        hc_file = self.data_root / "host-context" / f"{cid}.json"
        self.assertTrue(hc_file.is_file())
        c_get, slot_read = _http_json(
            "GET",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/host-context",
            token=self.token,
        )
        self.assertEqual(c_get, 200)
        self.assertEqual(slot_read["context"], payload)

        # Outbound host_context.updated event fired.
        kind, hc_ev = sub.next(timeout=1.0)
        self.assertEqual(kind, "event")
        self.assertEqual(hc_ev["type"], "host_context.updated")
        self.assertEqual(hc_ev["sessionId"], cid)
        self.assertEqual(hc_ev["payload"]["action"], "updated")

        # Confirm conversation chat messages/events remain 100% clean (0 host-context messages injected!).
        c_ev, ev_page = _http_json(
            "GET",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/events",
            token=self.token,
        )
        self.assertEqual(c_ev, 200, ev_page)
        self.assertEqual(ev_page.get("events"), [])
        self.assertFalse((conv_dir / "messages.jsonl").exists())
        self.assertFalse((conv_dir / "events.jsonl").exists())
        self.assertNotIn("activeDocument", json.dumps(ev_page, ensure_ascii=False))

        # DELETE clears the host-context slot cleanly.
        c_del, slot_del = _http_json(
            "DELETE",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/host-context",
            token=self.token,
        )
        self.assertEqual(c_del, 200, slot_del)
        self.assertTrue(slot_del["cleared"])
        self.assertFalse(hc_file.exists())
        c_after, slot_after = _http_json(
            "GET",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/host-context",
            token=self.token,
        )
        self.assertEqual(c_after, 200)
        self.assertFalse(slot_after["exists"])

        # Path traversal via encoded session id MUST be rejected with 400.
        c_trav, _ = _http_json(
            "PUT",
            f"{self.base_url}/api/v2/conversations/threads/..%2Fescape/host-context",
            token=self.token,
            body={"x": 1},
        )
        self.assertEqual(c_trav, 400)

    def test_real_server_lifecycle_hooks_and_existing_route_parity(self):
        # 1. Create a real thread and open SSE stream for it.
        c_create, thread = _http_json(
            "POST",
            f"{self.base_url}/api/v2/conversations/threads",
            token=self.token,
            body={"title": "Lifecycle Hooks Test"},
        )
        self.assertEqual(c_create, 200, thread)
        cid = thread["id"]

        sse = _SSEClient(
            "127.0.0.1",
            self.port,
            f"/api/v2/events/stream?sessionId={urllib.parse.quote(cid)}",
            token=self.token,
            timeout=5.0,
        )
        self.addCleanup(sse.close)
        self.assertEqual(sse.status, 200)

        # 2. Publish a real artifact via HTTP -> artifact.created arrives on SSE < 1s.
        t_art = time.perf_counter()
        c_art, art = _http_json(
            "POST",
            f"{self.base_url}/api/v2/conversations/threads/{cid}/artifacts",
            token=self.token,
            body={"title": "Summary Report", "text": "# Done\nAll checks passed.", "format": "markdown"},
        )
        self.assertEqual(c_art, 200, art)
        art_frame = sse.read_frame()
        self.assertLess(time.perf_counter() - t_art, 1.0)
        self.assertEqual(art_frame["event"], "artifact.created")
        self.assertEqual(art_frame["json"]["payload"]["artifactId"], art["id"])
        self.assertEqual(art_frame["json"]["sessionId"], cid)

        # 3. Insert a real pending approval into permissions SQLite DB -> approval.requested arrives via bridge < 1s!
        permissions.freeze("run-perm-1", cid)
        req_id = "req-bridge-001"
        fp = "fp-bridge-001"
        row = {
            "id": req_id,
            "runId": "run-perm-1",
            "sessionId": cid,
            "action": {"kind": "host-shell", "argv": ["echo", "hello"]},
            "fingerprint": fp,
            "revision": permissions.profile(cid)["revision"],
            "mode": "ask",
            "createdAt": time.time(),
            "expiresAt": time.time() + 120,
            "state": "pending",
            "reason": "Waiting for approval",
            "reviewer": "human",
        }
        t_req = time.perf_counter()
        with permissions.database() as db:
            db.execute("INSERT INTO requests VALUES(?,?,?)", (req_id, "run-perm-1", json.dumps(row)))

        req_frame = sse.read_frame()
        self.assertLess(time.perf_counter() - t_req, 1.0)
        self.assertEqual(req_frame["event"], "approval.requested")
        self.assertEqual(req_frame["json"]["payload"]["requestId"], req_id)
        self.assertEqual(req_frame["json"]["runId"], "run-perm-1")

        # 4. Decide approval via real HTTP POST /api/v2/permissions/requests/<id>/decide -> approval.decided < 1s!
        t_dec = time.perf_counter()
        c_dec, dec = _http_json(
            "POST",
            f"{self.base_url}/api/v2/permissions/requests/{req_id}/decide",
            token=self.token,
            body={"decision": "allow", "fingerprint": fp},
        )
        self.assertEqual(c_dec, 200, dec)
        dec_frame = sse.read_frame()
        self.assertLess(time.perf_counter() - t_dec, 1.0)
        self.assertEqual(dec_frame["event"], "approval.decided")
        self.assertEqual(dec_frame["json"]["payload"]["requestId"], req_id)
        self.assertEqual(dec_frame["json"]["payload"]["decision"], "allow")
        sse.close()

        # 5. Existing /api/v2/lifecycle and /api/v2/events/trigger routes keep 100% parity.
        c_life, life = _http_json("GET", f"{self.base_url}/api/v2/lifecycle", token=self.token)
        self.assertEqual(c_life, 200, life)
        c_trig, trig = _http_json(
            "POST",
            f"{self.base_url}/api/v2/events/trigger",
            token=self.token,
            body={},
        )
        self.assertEqual(c_trig, 400, trig)

    def test_service_actions_emits_run_completed_and_run_failed_events(self):
        c_create, thread = _http_json(
            "POST",
            f"{self.base_url}/api/v2/conversations/threads",
            token=self.token,
            body={"title": "Run Lifecycle Reap Test"},
        )
        self.assertEqual(c_create, 200, thread)
        cid = thread["id"]
        conv_dir = sv._resolve_sid(cid)
        self.assertIsNotNone(conv_dir)

        sub = OE.subscribe(session_id=cid, types=["run.completed", "run.failed"])
        self.addCleanup(sub.close)

        class _ExitedProc:
            def __init__(self, pid: int, rc: int):
                self.pid = pid
                self.returncode = rc

            def poll(self):
                return self.returncode

        # Completed run
        (conv_dir / "runtime.json").write_text(
            json.dumps({"run_id": "run-ok-1", "pid": 44441, "phase": "finished", "state": "completed", "outcome": "success"}),
            encoding="utf-8",
        )
        sv.PROCS[cid] = _ExitedProc(44441, 0)
        self.srv._next_process_reap = 0
        self.srv.service_actions()
        kind_ok, ev_ok = sub.next(timeout=1.0)
        self.assertEqual(kind_ok, "event")
        self.assertEqual(ev_ok["type"], "run.completed")
        self.assertEqual(ev_ok["runId"], "run-ok-1")
        self.assertEqual(ev_ok["payload"]["exitCode"], 0)

        # Failed run
        (conv_dir / "runtime.json").write_text(
            json.dumps({"run_id": "run-err-2", "pid": 44442, "phase": "finished", "state": "failed", "outcome": "error"}),
            encoding="utf-8",
        )
        sv.PROCS[cid] = _ExitedProc(44442, 1)
        self.srv._next_process_reap = 0
        self.srv.service_actions()
        kind_err, ev_err = sub.next(timeout=1.0)
        self.assertEqual(kind_err, "event")
        self.assertEqual(ev_err["type"], "run.failed")
        self.assertEqual(ev_err["runId"], "run-err-2")
        self.assertEqual(ev_err["payload"]["exitCode"], 1)

    def test_sse_query_last_event_id_and_types_filter_and_callback_url_alias(self):
        # Publish mixed events before subscribing via query params.
        e1 = OE.publish("run.started", session_id="sess-q", payload={"n": 1})
        e2 = OE.publish("artifact.created", session_id="sess-q", payload={"n": 2})
        e3 = OE.publish("run.completed", session_id="sess-q", payload={"n": 3})

        sse = _SSEClient(
            "127.0.0.1",
            self.port,
            f"/api/v2/events/stream?sessionId=sess-q&types=artifact.created,run.completed&lastEventId={e1['id']}",
            token=self.token,
            timeout=3.0,
        )
        self.addCleanup(sse.close)
        self.assertEqual(sse.status, 200)
        f1 = sse.read_frame()
        f2 = sse.read_frame()
        self.assertEqual([(f1["id"], f1["event"]), (f2["id"], f2["event"])], [
            (str(e2["id"]), "artifact.created"),
            (str(e3["id"]), "run.completed"),
        ])
        sse.close()

        # Register callback via `callbackUrl` field alias and delete via query param `?id=...`.
        code, reg = _http_json(
            "POST",
            f"{self.base_url}/api/v2/events/callbacks",
            token=self.token,
            body={"callbackUrl": "http://127.0.0.1:65432/alias-hook"},
        )
        self.assertEqual(code, 201, reg)
        cid = reg["callback"]["id"]
        c_one, one = _http_json("GET", f"{self.base_url}/api/v2/events/callbacks/{cid}", token=self.token)
        self.assertEqual(c_one, 200)
        self.assertEqual(one["callback"]["url"], "http://127.0.0.1:65432/alias-hook")
        c_del, d = _http_json("DELETE", f"{self.base_url}/api/v2/events/callbacks?id={cid}", token=self.token)
        self.assertEqual(c_del, 200, d)
        self.assertTrue(d["deleted"])


if __name__ == "__main__":
    unittest.main()
