"""Offline v2 host lifecycle, reconnection and generated contract tests."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "sdk" / "python")]

from loop.workbench_protocol import SCHEMA
from modot_sdk import HeadlessServer, ModotClient, ModotError
from tools import generate_workbench_protocol


def _doc():
    return json.loads((ROOT / "docs/api/openapi.v2.json").read_text(encoding="utf-8"))


class HostContractTests(unittest.TestCase):
    def test_generated_openapi_matches_renderer_and_all_refs_resolve(self):
        doc = _doc()
        self.assertEqual(doc["openapi"], "3.1.0")
        self.assertEqual(doc["components"]["securitySchemes"]["BearerAuth"]["scheme"], "bearer")
        self.assertIn({"BearerAuth": []}, doc["security"])
        self.assertTrue(doc["servers"][0]["url"].startswith("http://127.0.0.1:"))
        defs = doc["components"]["schemas"]
        self.assertEqual(json.loads(json.dumps(defs).replace("#/components/schemas/", "#/$defs/")), SCHEMA["$defs"])
        for name in re.findall(r'"\$ref":\s*"([^"]+)"', json.dumps(doc)):
            self.assertTrue(name.startswith("#/components/schemas/"), name)
            self.assertIn(name.split("/")[-1], defs)
        ids = set()
        for path, item in doc["paths"].items():
            self.assertTrue(path.startswith("/api/v2/"))
            self.assertEqual(set(re.findall(r"{(\w+)}", path)),
                             {p["name"] for p in item.get("parameters", []) if p.get("required")})
            for method, op in item.items():
                if method == "parameters":
                    continue
                self.assertNotIn(op["operationId"], ids)
                ids.add(op["operationId"])
                self.assertIn("401", op["responses"])
        self.assertTrue({"streamEvents", "registerMcp", "setHostContext", "createConversation",
                         "triggerEvent", "decideApproval", "shutdown"} <= ids)
        stream = doc["paths"]["/api/v2/events/stream"]["get"]
        self.assertIn("Last-Event-ID", [p["name"] for p in stream["parameters"]])
        self.assertIn("text/event-stream", stream["responses"]["200"]["content"])
        for path, expected in generate_workbench_protocol.render_outputs().items():
            self.assertEqual((ROOT / path).read_text(encoding="utf-8"), expected, path)

    def test_auto_resume_preserves_last_complete_event(self):
        received = []

        class DropStream(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(self.headers.get("Last-Event-ID"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if len(received) == 1:
                    self.wfile.write(b': ping\n\nid: 7\ndata: {"id":7}\n\nid: 8\ndata: {"id":')
                else:
                    self.wfile.write(b'id: 8\r\ndata: {"id":8}\r\n\r\n')

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), DropStream) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                client = ModotClient(f"http://127.0.0.1:{srv.server_port}", "fixture")
                with closing(client.events(last_event_id=6)) as events:
                    self.assertEqual([next(events)["id"], next(events)["id"]], [7, 8])
                self.assertEqual(received, ["6", "7"])
            finally:
                srv.shutdown()
                thread.join(2)

    def test_real_headless_host(self):
        with tempfile.TemporaryDirectory(prefix="host-v2-") as data:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MODOT_", "HARNESS_"))}
            with patch.dict(os.environ, env, clear=True):
                host = HeadlessServer(data, server=ROOT / "bin/server.py")
            try:
                self._exercise_host(host, data, env)
            finally:
                receipt = host.shutdown()
            self.assertTrue(receipt["serverShuttingDown"])
            self.assertEqual(host.process.returncode, 0)
            self.assertFalse(host.ready_path.exists())

    def _exercise_host(self, host, data, env):
        ready = json.loads(host.ready_path.read_text(encoding="utf-8"))
        self.assertEqual(ready["pid"], host.process.pid)
        self.assertTrue(ready["headless"])
        self.assertNotIn("token", ready)
        self.assertEqual(Path(ready["tokenPath"]).resolve(), (Path(data) / "api-token").resolve())
        client = host.client
        self.assertEqual(ready["baseUrl"], client.base_url)
        with self.assertRaises(ModotError) as denied:
            ModotClient(client.base_url, "invalid").request("GET", "/api/v2/lifecycle")
        self.assertEqual(denied.exception.status, 401)
        definitions = _doc()["components"]["schemas"]

        def check(name, result):
            self.assertTrue(set(definitions[name]["required"]) <= result.keys(), name)

        server = client.register_mcp({"id": "sample", "command": sys.executable, "transport": "stdio",
                                      "args": ["-B", str(ROOT / "sdk/examples/local_mcp.py")], "allowWrite": False})
        check("HostMcpService", server)
        self.assertEqual(server["pluginId"], "host:sample")
        catalog = client.request("POST", "/api/v2/plugins/host:sample/tools", {"server": "sample"})
        self.assertEqual(catalog["tools"][0]["spec"]["name"], "read_selection")

        thread = client.create_conversation("Embedded host")
        check("Conversation", thread)
        cid = thread["id"]
        context = client.set_host_context(cid, {"selection": "context only"})
        check("HostContext", context)
        self.assertEqual(client.get_host_context(cid), context)
        client.timeout = 10  # Shorter than the 15 s heartbeat, so a missing event fails the test.
        self.assertNotIn("context only", json.dumps(client.request("GET", f"/api/v2/conversations/threads/{cid}/events")))
        with closing(client.events(session_id=cid, last_event_id=0, reconnect=False)) as events:
            first = next(events)
            check("OutboundEvent", first)
            self.assertEqual(first["type"], "host_context.updated")
        client.set_host_context(cid, {"focus": "new"}, merge=True)
        with closing(client.events(session_id=cid, last_event_id=first["id"], reconnect=False)) as events:
            second = next(events)
            self.assertGreater(second["id"], first["id"])
            self.assertEqual(second["payload"]["revision"], 2)
            self.assertEqual(client.get_host_context(cid)["context"]["selection"], "context only")

            # No matching plan exists in the empty data root. The idempotency store is real.
            event = client.trigger_event("sample.changed", eventId="example-one")
            check("EventReceipt", event)
            self.assertEqual(event["dispatched"], [])
            self.assertFalse(event["deduplicated"])
            self.assertTrue(client.trigger_event("sample.changed", eventId="example-one")["deduplicated"])

            with subprocess.Popen([sys.executable, "-B", str(ROOT / "tests/m4_5_approval_worker.py"), cid],
                                  cwd=ROOT, env={**env, "HARNESS_DATA": data}, stdout=subprocess.PIPE,
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as worker:
                try:
                    row = next(events)
                    self.assertEqual(row["type"], "approval.requested")
                    action = row["payload"]
                    with self.assertRaises(ModotError) as expired:
                        client.decide_approval(action["requestId"], "stale", "allow")
                    self.assertEqual(expired.exception.status, 409)
                    result = client.decide_approval(action["requestId"], action["fingerprint"], "deny")
                    self.assertTrue(result["ok"])
                    decided = next(events)
                    self.assertEqual(decided["type"], "approval.decided")
                    self.assertEqual(decided["payload"]["requestId"], action["requestId"])
                    self.assertEqual(decided["payload"]["decision"], "deny")
                    self.assertEqual(worker.communicate(timeout=10)[0].strip(), b"denied")
                    self.assertEqual(worker.returncode, 0)
                finally:
                    if worker.poll() is None:
                        worker.kill()
                        worker.wait()
        self.assertTrue(client.clear_host_context(cid)["cleared"])
        self.assertEqual(client.request("DELETE", "/api/v2/host/mcp-servers/sample")["removed"], "sample")
        self.assertEqual(client.request("GET", "/api/v2/lifecycle")["processes"], [])


if __name__ == "__main__":
    unittest.main()
