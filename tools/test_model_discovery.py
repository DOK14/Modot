"""Real local HTTP model discovery; no user credentials or paid calls."""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from loop import models as M


class Discovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.requests = []
        self.headers = []
        self.reply = {"data": [{"id": "fixture"}, {"id": "vendor/" + "x" * 120}]}
        self.status = 200
        self.redirect = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                owner.requests.append((self.path, self.headers.get("Authorization")))
                owner.headers.append(dict(self.headers))
                self.send_response(owner.status)
                if owner.redirect:
                    self.send_header("Location", owner.redirect)
                self.end_headers()
                self.wfile.write(json.dumps(owner.reply).encode())

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = "http://127.0.0.1:%s/v1" % self.server.server_port
        self.secret = "fixture-private-key-123456"
        self.env = patch.dict(os.environ, {
            "HARNESS_DATA": self.tmp.name,
            "HARNESS_MODELS": str(Path(self.tmp.name) / "models.json"),
            "HARNESS_CREDS": str(Path(self.tmp.name) / "absent.env"),
            "HARNESS_BASE_URL": self.base,
            "HARNESS_API_KEY": self.secret,
            "HARNESS_MODEL": "fixture", "HARNESS_PROXY": "",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def test_catalog_and_full_identifiers_without_configuration_write(self):
        before = M.revision()
        self.reply["data"] += [{"id": "fixture"}, {"id": self.secret}, {"id": "bad\nname"}]
        r = M.probe(self.base, self.secret)
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["models"]), 2)
        self.assertEqual(r["omitted"], 2)
        self.assertIsNone(r["provider"])
        self.assertEqual(r["list_url"], self.base + "/models")
        self.assertGreater(r["fetched_at"], 0)
        self.assertNotIn(self.secret, json.dumps(r))
        self.assertEqual(M.revision(), before)
        long_id = r["models"][-1]
        p = M.upsert(base_url=self.base, api_key=self.secret, model=long_id)
        self.assertTrue(p["ok"])
        self.assertEqual(M.load()["profiles"][0]["model"], long_id)

    def test_saved_key_is_bound_to_original_endpoint(self):
        p = M.upsert(base_url=self.base, api_key=self.secret, model="fixture")
        self.assertTrue(M.probe(pid=p["id"])["ok"])
        self.assertEqual(self.requests[-1][1], "Bearer " + self.secret)
        before = M.revision()
        other = self.base.replace("/v1", "/other")
        n = len(self.requests)
        self.assertFalse(M.probe(base_url=other, pid=p["id"])["ok"])
        self.assertFalse(M.upsert(pid=p["id"], base_url=other)["ok"])
        self.assertEqual(len(self.requests), n)
        self.assertEqual(M.revision(), before)
        self.assertTrue(M.probe(other, "new-explicit-key", pid=p["id"])["ok"])
        self.assertEqual(self.requests[-1], ("/other/models", "Bearer new-explicit-key"))

    def test_partial_new_fields_do_not_borrow_environment_credentials(self):
        self.assertFalse(M.probe(base_url=self.base)["ok"])
        self.assertFalse(M.probe(api_key="new-key")["ok"])
        self.assertFalse(M.probe(pid="deleted")["ok"])
        self.assertEqual(self.requests, [])
        self.assertTrue(M.probe()["ok"])

    def test_redirect_does_not_forward_key(self):
        self.status = 302
        self.redirect = self.base + "/redirected"
        r = M.probe(self.base, self.secret)
        self.assertFalse(r["ok"])
        self.assertEqual(len(self.requests), 1)
        self.assertIn("重定向", r["why"])

    def test_http_error_and_invalid_url_never_echo_credentials(self):
        self.status = 401
        self.reply = {"error": self.secret}
        r = M.probe(self.base, self.secret)
        self.assertFalse(r["ok"])
        self.assertIn("401", r["why"])
        self.assertNotIn(self.secret, json.dumps(r))
        n = len(self.requests)
        for base in [self.base + "?api_key=" + self.secret, "https://name:password@example.com/v1", "https://api.deepseek.com:bad"]:
            self.assertFalse(M.probe(base, self.secret)["ok"])
        self.assertEqual(len(self.requests), n)

    def test_official_source_is_endpoint_based_not_model_name(self):
        self.assertEqual(M.model_source("https://api.deepseek.com/v1")["id"], "deepseek")
        self.assertEqual(M.model_source("https://api.deepseek.com")["id"], "deepseek")
        for base in ["https://api.deepseek.com.attacker.example/v1", "https://api.deepseek.com:444/v1", "https://api.deepseek.com/custom", self.base]:
            self.assertIsNone(M.model_source(base))

    def test_all_presets_have_sources_and_only_exact_service_matches(self):
        from loop.model_catalog import PROVIDERS, model_source
        ids = [p["id"] for p in PROVIDERS]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({"deepseek", "glm", "kimi", "openai", "anthropic", "gemini", "grok"}.issubset(ids))
        for p in PROVIDERS:
            self.assertTrue(p["docs_url"].startswith("https://"))
            if not p["base_url"]:
                self.assertTrue(p.get("requires_endpoint") or not p["runtime_supported"])
                continue
            self.assertEqual(model_source(p["base_url"])["id"], p["id"])
            self.assertIsNone(model_source(p["base_url"] + "/another-tenant"))
            self.assertIsNone(model_source(p["base_url"] + "?key=secret"))
            for alias in p.get("aliases", []):
                self.assertEqual(model_source(alias)["id"], p["id"])
        self.assertEqual(model_source("https://my-resource.openai.azure.com/openai/v1")["id"], "azure")
        self.assertIsNone(model_source("https://my-resource.openai.azure.com.evil.example/openai/v1"))

    def test_anthropic_version_header_uses_owned_discovery_request(self):
        with patch("loop.model_catalog.model_source", return_value={"version_header": "2026-10-21"}):
            self.assertTrue(M.probe(self.base, self.secret)["ok"])
        self.assertEqual(self.headers[-1].get("Anthropic-Version"), "2026-10-21")
        self.assertEqual(self.headers[-1]["Authorization"], "Bearer " + self.secret)

    def test_official_gpt_budget_field_preserves_other_endpoints(self):
        from loop.provider import OpenAICompatProvider, Msg
        p = object.__new__(OpenAICompatProvider)
        p.model, p.max_tokens, p.reasoning_effort = "chosen-model", 8192, ""
        for endpoint in ["https://api.openai.com/v1", "https://my-resource.openai.azure.com/openai/v1"]:
            p.base_url = endpoint
            body = p._body([Msg(role="user", content="test")], [])
            self.assertEqual(body["max_completion_tokens"], 8192)
            self.assertNotIn("max_tokens", body)
            from loop.context_manager import assess
            self.assertEqual(assess(body, 100000)["reservedOutput"], 8192)
        p.base_url = self.base
        self.assertEqual(p._body([Msg(role="user", content="test")], [])["max_tokens"], 8192)

    def test_paginated_catalog_is_not_claimed_complete(self):
        self.reply["has_more"] = True
        self.assertTrue(M.probe(self.base, self.secret)["has_more"])


if __name__ == "__main__":
    unittest.main()
