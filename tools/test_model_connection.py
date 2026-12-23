"""设置页从目录到首轮对话。所有请求发往临时的本机 HTTP 服务。"""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from loop import limits, models


class ModelConnection(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HARNESS_DATA": str(self.root), "HARNESS_MODELS": str(self.root / "models.json"),
            "HARNESS_CREDS": str(self.root / "absent.env"), "HARNESS_PROXY": "",
        }))
        self.requests = []
        self.status = 200
        self.key = "temporary-local-fixture"
        self.catalogue = {"models": [{"id": "vendor/chat", "context_window": 131072, "max_output_tokens": 4096},
                                     {"name": "vendor/other", "context_window": 8192}]}
        self.stream = b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.command, self.path, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(owner.catalogue).encode())

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                owner.requests.append((self.command, self.path, self.headers.get("Authorization"), body))
                if not owner.status:
                    self.close_connection = True
                    return
                self.send_response(owner.status)
                if owner.status == 302:
                    self.send_header("Location", owner.base + "/other")
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(owner.stream if owner.status == 200 else owner.key.encode())

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.base = f"http://127.0.0.1:{server.server_port}/v1"

    def action(self, act, **fields):
        return models.user_action(dict(dict(act=act, base_url="  " + self.base + "/chat/completions/  ",
                                            api_key="  " + self.key + "  ", model=" vendor/chat "), **fields))

    def test_directory_then_chat_test_and_first_use(self):
        revision = models.revision()
        self.assertEqual(self.action("probe")["models"], ["vendor/chat", "vendor/other"])
        self.assertEqual(self.requests, [("GET", "/v1/models", "Bearer " + self.key)])
        result = self.action("test_chat", messages=[dict(content="private")], tools=[dict(name="private")])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["chatStatus"], "ok")
        self.assertGreaterEqual(result["elapsedMs"], 0)
        self.assertEqual(models.revision(), revision)
        method, path, auth, body = self.requests[-1]
        self.assertEqual((method, path, auth), ("POST", "/v1/chat/completions", "Bearer " + self.key))
        self.assertTrue(body["stream"])
        self.assertLessEqual(body["max_tokens"], 128)
        self.assertEqual(body["model"], "vendor/chat")
        self.assertEqual(len(body["messages"]), 1)
        self.assertNotIn("private", str(body))
        self.assertNotIn("tools", body)
        self.assertTrue(self.action("save")["ok"])
        self.assertEqual(models.load()["profiles"][0]["base_url"], self.base)
        limits._pending.cache_clear()  # 下一轮进程必须能从磁盘复用
        self.assertEqual(limits.probe_limits(self.base, self.key, "vendor/chat"), (131072, 4096))
        self.assertEqual(len(self.requests), 2)
        self.catalogue["models"][0]["context_window"] = 32768
        self.assertEqual(limits.probe_limits(self.base, "another", "vendor/chat"), (32768, 4096))
        self.assertEqual(len(self.requests), 3)

    def test_default_and_profile_are_one_write(self):
        first = self.action("save", name="first")["id"]
        second = self.action("save", name="second")["id"]
        self.assertEqual(models.load()["main"], first)
        old = models.revision()
        with patch.object(models, "save", wraps=models.save) as write:
            self.assertTrue(self.action("save", id=second, useAsDefault=True, expectedRevision=old)["ok"])
            self.assertEqual(write.call_count, 1)
        self.assertEqual(models.load()["main"], second)
        self.assertFalse(self.action("save", id=first, useAsDefault=True, expectedRevision=old)["ok"])
        self.assertEqual(models.load()["main"], second)
        third = self.action("save", name="third", useAsDefault=True)["id"]
        self.assertEqual(models.load()["main"], third)
        self.assertEqual(self.requests, [])

    def test_existing_key_stays_at_original_endpoint(self):
        pid = self.action("save")["id"]
        self.assertTrue(self.action("test_chat", id=pid, api_key="")["ok"])
        for act in ("probe", "save", "test_chat"):
            self.assertFalse(self.action(act, id=pid, api_key="", base_url=self.base + "/other")["ok"])
        self.assertFalse(models.user_action({"act": "test_chat"})["ok"])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][2], "Bearer " + self.key)

    def check_failure(self, expected):
        count = len(self.requests)
        result = self.action("test_chat")
        self.assertEqual(len(self.requests), count + 1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["chatStatus"], expected)
        self.assertEqual(result["code"], expected)
        self.assertEqual(result["error"], result["why"])
        self.assertNotIn(self.key, str(result))
        self.assertGreaterEqual(result["elapsedMs"], 0)

    def test_http_failures_do_not_redirect_retry_or_echo(self):
        for status, expected in ((401, "auth"), (403, "auth"), (402, "limit"), (429, "limit"),
                                 (302, "rejected"), (404, "rejected"), (0, "network")):
            with self.subTest(status=status):
                self.status = status
                self.check_failure(expected)

    def test_partial_empty_and_truncated_streams_fail(self):
        for payload in (b'{"choices":[]}', b'data: [DONE]\n\n',
                        b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n',
                        self.stream.replace(b'"stop"', b'"length"')):
            with self.subTest(payload=payload):
                self.stream = payload
                self.check_failure("invalid")
