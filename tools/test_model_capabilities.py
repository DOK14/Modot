"""Model directory capabilities are bound to the effective account, endpoint and model."""

import json
from io import BytesIO
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from loop import limits, model_capabilities, models, netpath


DEEPSEEK = "https://api.deepseek.com/v1"
GROK = "https://api.x.ai/v1"
DEEPSEEK_MODEL = {
    "id": "deepseek-flash",
    "context_window": 1048576,
    "max_input_tokens": 900000,
    "max_output_tokens": 393216,
    "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
}


class Catalog:
    def __init__(self, responses):
        self.responses = responses
        self.requests = []
        self.headers = []

    def open(self, request, **_):
        parsed = urlsplit(request.full_url)
        self.requests.append((parsed.hostname, parsed.path))
        self.headers.append(dict(request.header_items()))
        key = parsed.path + ("?" + parsed.query if parsed.query else "")
        payload = self.responses[key] if key in self.responses else self.responses[parsed.path]
        return BytesIO(json.dumps(payload).encode("utf-8"))


class ModelCapabilitiesTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("HARNESS_")}
        environment["HARNESS_MODELS"] = str(Path(temporary.name) / "models.json")
        environment["HARNESS_DATA"] = temporary.name
        self.enterContext(patch.dict(os.environ, environment, clear=True))
        self.enterContext(patch.object(models, "_creds", return_value={}))
        self.enterContext(patch("loop.provider.OpenAICompatProvider._read_creds", return_value={}))

    def make_profile(self, endpoint, model):
        result = models.user_action(dict(act="save", name=model, base_url=endpoint, model=model,
                                         api_key="fixture-metadata-key"))
        self.assertTrue(result["ok"], result)
        return result["id"]

    def action(self, act, ident="", **fields):
        return models.user_action(dict(act=act, id=ident, expectedRevision=models.revision(), **fields))

    def catalog(self, **responses):
        fixture = Catalog(responses)
        self.enterContext(patch.object(netpath, "opener", return_value=fixture))
        return fixture

    def test_deepseek_normalization_keeps_independent_fields(self):
        caps = model_capabilities.from_model("deepseek", DEEPSEEK_MODEL)
        self.assertEqual(caps, dict(source="endpoint", totalContextTokens=1048576,
                                    maxInputTokens=900000, maxOutputTokens=393216,
                                    reasoningEfforts=["none", "low", "high", "max"],
                                    defaultReasoningEffort="high"))
        self.assertEqual(model_capabilities.from_model("grok", {
            "context_length": True, "max_input_tokens": 2**60, "max_output_tokens": "4096",
            "capabilities": {"reasoning_effort": ["low", "low", {}, "secret-dump"],
                             "default_reasoning_effort": "injected"},
        }), dict(source="endpoint", reasoningEfforts=["low"]))

    def test_probe_refresh_and_choice(self):
        ident = self.make_profile(DEEPSEEK, "deepseek-flash")
        catalog = self.catalog(**{"/v1/models": {"data": [DEEPSEEK_MODEL]}})
        probe = self.action("probe", ident)
        self.assertEqual(probe["models"], ["deepseek-flash"])
        self.assertIn("deepseek-flash", probe["capabilitiesByModel"])
        self.assertNotIn("capabilities", models.public()["profiles"][0])
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertEqual(catalog.requests, [("api.deepseek.com", "/v1/models")] * 2)
        self.assertEqual(self.action("reasoning", ident, reasoningEffort="medium")["code"],
                         "reasoning_unsupported")
        self.assertTrue(self.action("reasoning", ident, reasoningEffort="low")["ok"])
        live = models.public()["effective"]["main"]
        self.assertEqual((live["profileId"], live["reasoningEffort"], live["reasoningSource"]),
                         (ident, "low", "profile"))
        self.assertNotIn("fixture-metadata-key", json.dumps(models.public()))
        self.assertTrue(self.action("reasoning", ident, reasoningEffort="")["ok"])
        self.assertEqual(models.resolve()["reasoningEffort"], "")

    def test_grok_alias_gets_supplement_and_unknown_fields_stay_unknown(self):
        ident = self.make_profile(GROK, "grok-current")
        catalog = self.catalog(**{
            "/v1/models": {"data": [{"id": "grok-id", "aliases": ["grok-current"], "context_length": 500000}]},
            "/v1/language-models": {"models": [{
                "id": "grok-id", "capabilities": {"reasoning_effort": ["low", "high", "xhigh"],
                                                  "default_reasoning_effort": "high"},
            }]},
        })
        result = self.action("capabilities", ident)
        self.assertTrue(result["ok"], result)
        self.assertEqual(catalog.requests, [("api.x.ai", "/v1/models"), ("api.x.ai", "/v1/language-models")])
        caps = models.public()["effective"]["main"]["capabilities"]
        self.assertEqual(caps["totalContextTokens"], 500000)
        self.assertEqual(caps["reasoningEfforts"], ["low", "high", "xhigh"])
        self.assertNotIn("maxInputTokens", caps)
        self.assertNotIn("maxOutputTokens", caps)

    def test_grok_adaptive_is_an_explicit_modot_choice_separate_from_endpoint_levels(self):
        ident = self.make_profile(GROK, "grok-4.7")
        levels = ["low", "high", "adaptive"]
        self.catalog(**{"/v1/models": {"data": [{
            "id": "grok-4.7", "capabilities": {"reasoning_effort": levels, "default_reasoning_effort": "high"},
        }]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertNotIn("reasoningEffort", models.resolve())
        expected = dict(source="endpoint", reasoningEfforts=["low", "high"], defaultReasoningEffort="high")
        for choice in ("high", "adaptive", "", "low"):
            with self.subTest(choice=choice):
                self.assertTrue(self.action("reasoning", ident, reasoningEffort=choice)["ok"])
                self.assertEqual(models.load()["profiles"][0]["reasoningEffort"], choice)
                public = models.public()
                for row in (public["profiles"][0], public["effective"]["main"], models.resolve()):
                    self.assertTrue(row["adaptiveReasoning"])
                    self.assertEqual(row["capabilities"], expected)
                    self.assertEqual(row["reasoningEffort"], choice)

    def test_adaptive_needs_distinct_reported_levels_and_a_direct_grok_connection(self):
        ident = self.make_profile(DEEPSEEK, "deepseek-flash")
        catalog = self.catalog(**{"/v1/models": {"data": [DEEPSEEK_MODEL]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertNotIn("adaptiveReasoning", models.public()["effective"]["main"])
        self.assertEqual(self.action("reasoning", ident, reasoningEffort="adaptive")["code"],
                         "reasoning_unsupported")
        levels = ["low", "high"]
        catalog.responses["/v1/models"] = {"data": [{"id": "grok-4.7", "capabilities": {"reasoning_effort": levels}}]}
        with patch.dict(os.environ, HARNESS_BASE_URL="https://us.api.x.ai/v1", HARNESS_MODEL="grok-4.7",
                        HARNESS_API_KEY="fixture-grok-runtime"):
            self.assertTrue(self.action("capabilities")["ok"])
            self.assertTrue(self.action("reasoning", reasoningEffort="adaptive")["ok"])
            self.assertEqual(models.public()["effective"]["main"]["reasoningEffort"], "adaptive")
            with patch.dict(os.environ, HARNESS_API_KEY="another-fixture"):
                self.assertNotIn("reasoningEffort", models.resolve())
            levels[:] = ["low", "low", "adaptive"]
            self.assertTrue(self.action("capabilities")["ok"])
            self.assertNotIn("adaptiveReasoning", models.resolve())
            self.assertNotIn("reasoningEffort", models.resolve())
            self.assertEqual(self.action("reasoning", reasoningEffort="adaptive")["code"],
                             "reasoning_unsupported")
            levels.append("high")
            self.assertTrue(self.action("capabilities")["ok"])
            self.assertEqual(models.resolve()["reasoningEffort"], "adaptive")

    def test_gemini_native_supplement_probing_extracts_limits_and_thinking(self):
        gemini_base = "https://generativelanguage.googleapis.com/v1beta/openai"
        ident = self.make_profile(gemini_base, "gemini-4-neon")
        catalog = self.catalog(**{
            # 模拟官方 OpenAI 兼容 /v1beta/openai/models：既不带容量字段，也可能只返回第一页而不含新模型。
            "/v1beta/openai/models": {
                "object": "list",
                "data": [{"id": "models/gemini-2.5-flash", "object": "model", "owned_by": "google"}],
            },
            "/v1beta/models/gemini-4-neon": {
                "name": "models/gemini-4-neon",
                "inputTokenLimit": 1048576,
                "outputTokenLimit": 65536,
                "thinking": True,
            },
        })
        result = self.action("capabilities", ident)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result.get("capabilitiesEmpty"))
        self.assertEqual(
            catalog.requests,
            [
                ("generativelanguage.googleapis.com", "/v1beta/openai/models"),
                ("generativelanguage.googleapis.com", "/v1beta/models/gemini-4-neon"),
            ],
        )
        # 原生端点必须走 X-Goog-Api-Key 头，不能发 Authorization: Bearer。
        native_headers = {k.lower(): v for k, v in catalog.headers[-1].items()}
        self.assertEqual(native_headers.get("x-goog-api-key"), "fixture-metadata-key")
        self.assertNotIn("authorization", native_headers)

        caps = models.public()["effective"]["main"]["capabilities"]
        self.assertEqual(caps["maxInputTokens"], 1048576)
        self.assertEqual(caps["maxOutputTokens"], 65536)
        self.assertEqual(caps["reasoningEfforts"], ["low", "medium", "high", "xhigh"])

        # 2.5 Flash 支持关闭思考（none）；验证能保存并生效。
        flash_id = self.make_profile(gemini_base, "gemini-2.5-flash")
        catalog.responses["/v1beta/models/gemini-2.5-flash"] = {
            "name": "models/gemini-2.5-flash",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
            "thinking": True,
        }
        self.assertTrue(self.action("capabilities", flash_id)["ok"])
        self.assertTrue(self.action("select", flash_id, role="main")["ok"])
        flash_caps = models.public()["effective"]["main"]["capabilities"]
        self.assertEqual(flash_caps["reasoningEfforts"], ["none", "low", "medium", "high"])
        self.assertTrue(self.action("reasoning", flash_id, reasoningEffort="none")["ok"])
        self.assertEqual(models.resolve()["reasoningEffort"], "none")

    def test_gemini_38_flash_rejects_minimal_but_keeps_known_supported_efforts(self):
        ident = self.make_profile("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-3.8-flash")
        self.catalog(**{
            "/v1beta/openai/models": {"data": [{"id": "gemini-3.8-flash"}]},
            "/v1beta/models/gemini-3.8-flash": {
                "name": "models/gemini-3.8-flash",
                "inputTokenLimit": 1048576,
                "outputTokenLimit": 65536,
                "thinking": True,
            },
        })
        result = self.action("capabilities", ident)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["capabilities"], {
            "source": "endpoint",
            "maxInputTokens": 1048576,
            "maxOutputTokens": 65536,
            "reasoningEfforts": ["low", "medium", "high"],
        })
        self.assertEqual(self.action("reasoning", ident, reasoningEffort="minimal")["code"],
                         "reasoning_unsupported")
        self.assertTrue(self.action("reasoning", ident, reasoningEffort="medium")["ok"])
        self.assertEqual(models.resolve()["reasoningEffort"], "medium")

    def test_gemini_reasoning_fallback_uses_exact_documented_models(self):
        expected = {
            "gemini-3.6-flash": ["minimal", "low", "medium", "high"],
            "gemini-3-pro-preview": ["low", "high"],
            "gemini-4-hydrogen": ["low", "medium", "high", "xhigh"],
            "gemini-3.8-flash-unrecognized": [],
        }
        for model, efforts in expected.items():
            with self.subTest(model=model):
                caps = model_capabilities.from_model("gemini", {
                    "name": "models/" + model,
                    "inputTokenLimit": 1048576,
                    "thinking": True,
                })
                self.assertEqual(caps.get("reasoningEfforts", []), efforts)
                self.assertEqual(caps["maxInputTokens"], 1048576)

        caps = model_capabilities.from_model("gemini", {
            "id": "gemini-3.8-flash",
            "effort": {"supported_levels": ["low", "high"], "default_level": "low"},
            "thinking": True,
        })
        self.assertEqual(caps, {
            "source": "endpoint", "reasoningEfforts": ["low", "high"], "defaultReasoningEffort": "low",
        })

    def test_profile_capabilities_do_not_follow_endpoint_key_or_model_changes(self):
        ident = self.make_profile(DEEPSEEK, "deepseek-flash")
        catalog = self.catalog(**{"/v1/models": {"data": [DEEPSEEK_MODEL]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertTrue(self.action("reasoning", ident, reasoningEffort="max")["ok"])
        with patch.dict(os.environ, {"HARNESS_API_KEY": "fixture-different-key"}):
            live = models.public()["effective"]["main"]
            self.assertEqual(live["profileId"], "")
            self.assertNotIn("capabilities", live)
            self.assertNotIn("reasoningEffort", live)
            self.assertTrue(self.action("capabilities")["ok"])
            self.assertTrue(self.action("reasoning", reasoningEffort="low")["ok"])
            self.assertEqual(models.resolve()["reasoningEffort"], "low")
        self.assertEqual(models.resolve()["reasoningEffort"], "max")

        with patch.dict(os.environ, {"HARNESS_BASE_URL": GROK}):
            self.assertFalse(models.public()["effective"]["main"]["capabilityDiscovery"])
            self.assertEqual(self.action("capabilities")["code"], "capability_unavailable")
        self.assertEqual(len(catalog.requests), 2)

        changed = self.action("save", ident, api_key="another-fixture-key")
        self.assertTrue(changed["ok"], changed)
        live = models.public()["effective"]["main"]
        self.assertNotIn("capabilities", live)
        self.assertNotIn("reasoningEffort", live)

    def test_incomplete_refresh_preserves_the_users_saved_choice(self):
        ident = self.make_profile(DEEPSEEK, "deepseek-flash")
        catalog = self.catalog(**{"/v1/models": {"data": [DEEPSEEK_MODEL]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertTrue(self.action("reasoning", ident, reasoningEffort="high")["ok"])
        catalog.responses["/v1/models"] = {"data": [{"id": "deepseek-flash", "context_window": 1048576}]}
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertEqual(models.load()["profiles"][0]["reasoningEffort"], "high")
        self.assertNotIn("reasoningEffort", models.resolve())
        catalog.responses["/v1/models"] = {"data": [DEEPSEEK_MODEL]}
        self.assertTrue(self.action("capabilities", ident)["ok"])
        self.assertEqual(models.resolve()["reasoningEffort"], "high")

    def test_refresh_discards_stale_result_during_network_roundtrip(self):
        ident = self.make_profile(DEEPSEEK, "deepseek-flash")

        def probe(**_):
            updated = self.action("save", ident, model="deepseek-v4-pro")
            self.assertTrue(updated["ok"])
            return dict(ok=True, selectedModelFound=True, selectedCapabilities=
                        model_capabilities.from_model("deepseek", DEEPSEEK_MODEL))

        with patch.object(models, "probe", side_effect=probe):
            self.assertEqual(self.action("capabilities", ident)["code"], "stale_models")
        self.assertEqual(models.resolve()["model"], "deepseek-v4-pro")
        self.assertNotIn("capabilities", models.resolve())

    def test_additional_provider_families_parse_only_declared_limits(self):
        self.assertEqual(model_capabilities.family("https://openrouter.ai/api/v1"), "openrouter")
        self.assertEqual(model_capabilities.family("https://api.mistral.ai/v1"), "mistral")
        self.assertEqual(model_capabilities.family("https://api.groq.com/openai/v1"), "groq")
        self.assertEqual(model_capabilities.family("https://generativelanguage.googleapis.com/v1beta/openai"), "gemini")
        self.assertEqual(model_capabilities.family("https://api.openai.com/v1"), "")

        openrouter_caps = model_capabilities.from_model("openrouter", {
            "id": "anthropic/claude-sonnet-4",
            "context_length": 200000,
            "top_provider": {"max_completion_tokens": 64000},
        })
        self.assertEqual(openrouter_caps, {
            "source": "endpoint",
            "totalContextTokens": 200000,
            "maxOutputTokens": 64000,
        })
        self.assertNotIn("maxInputTokens", openrouter_caps)

        mistral_caps = model_capabilities.from_model("mistral", {
            "id": "mistral-large-latest",
            "max_context_length": 131072,
        })
        self.assertEqual(mistral_caps, {"source": "endpoint", "totalContextTokens": 131072})

        gemini_caps = model_capabilities.from_model("gemini", {
            "id": "models/gemini-2.5-pro",
            "inputTokenLimit": 1048576,
            "outputTokenLimit": 65536,
        })
        self.assertEqual(gemini_caps, {
            "source": "endpoint",
            "maxInputTokens": 1048576,
            "maxOutputTokens": 65536,
        })
        self.assertNotIn("totalContextTokens", gemini_caps)

    def test_runtime_capacity_and_output_limit_align_with_probed_capabilities(self):
        from types import SimpleNamespace
        from loop import context_manager, provider as provider_mod

        ident = self.make_profile(GROK, "grok-4.7")
        self.catalog(**{
            "/v1/models": {"data": [{"id": "grok-id", "aliases": ["grok-4.7"], "context_length": 500000}]},
            "/v1/language-models": {"models": [{"id": "grok-id", "capabilities": {"reasoning_effort": ["low", "high"]}}]},
        })
        self.assertTrue(self.action("capabilities", ident)["ok"])
        resolved = models.resolve()
        session = SimpleNamespace(context_model_limits={}, context_user_limit=2000000)
        fake_provider = SimpleNamespace(
            base_url=resolved["base_url"],
            api_key=resolved["api_key"],
            model=resolved["model"],
            request_context_limit=0,
            model_capabilities=resolved["capabilities"],
        )
        with patch("loop.limits.probe_window", side_effect=AssertionError("should use cached capabilities")):
            self.assertEqual(context_manager.capacity_for(session, fake_provider), 500000)
            self.assertEqual(context_manager.model_window(session, fake_provider), 500000)

        # DeepSeek independent maxInputTokens caps effective input without overwriting total apiWindow.
        ds_id = self.make_profile(DEEPSEEK, "deepseek-flash")
        self.catalog(**{"/v1/models": {"data": [DEEPSEEK_MODEL]}})
        self.assertTrue(self.action("capabilities", ds_id)["ok"])
        self.assertTrue(self.action("select", ds_id, role="main")["ok"])
        ds_provider = provider_mod.OpenAICompatProvider()
        ds_session = SimpleNamespace(context_model_limits={}, context_user_limit=2000000)
        with patch("loop.limits.probe_window", side_effect=AssertionError("should use cached capabilities")):
            self.assertEqual(context_manager.capacity_for(ds_session, ds_provider), 900000)
            self.assertEqual(context_manager.model_window(ds_session, ds_provider), 1048576)

        # Endpoint-declared maxOutputTokens tighter than service default clamps provider.max_tokens.
        or_id = self.make_profile("https://openrouter.ai/api/v1", "anthropic/claude-sonnet-4")
        self.catalog(**{"/api/v1/models": {"data": [{
            "id": "anthropic/claude-sonnet-4",
            "context_length": 200000,
            "top_provider": {"max_completion_tokens": 32768},
        }]}})
        self.assertTrue(self.action("capabilities", or_id)["ok"])
        self.assertTrue(self.action("select", or_id, role="main")["ok"])
        or_provider = provider_mod.OpenAICompatProvider()
        self.assertEqual(or_provider.model_output_limit, 32768)
        self.assertEqual(or_provider.max_tokens, 32768)

    def test_custom_endpoint_can_refresh_raised_limits_with_the_selected_credentials(self):
        endpoint = "https://custom.example/v1"
        ident = self.make_profile(endpoint, "custom-model")
        row = dict(id="custom-model", context_window=65536, max_output_tokens=2048)
        catalog = self.catalog(**{"/v1/models": {"data": [row]}})
        route = (endpoint, "fixture-metadata-key", "custom-model")
        with patch("loop.limits._open_catalogue", side_effect=catalog.open):
            self.assertEqual(limits.probe_limits(*route), (65536, 2048))
            self.assertTrue(models.public()["effective"]["main"]["capabilityDiscovery"])
            row.update(context_window=131072, max_output_tokens=8192)
            self.assertTrue(self.action("capabilities", ident)["ok"])
            self.assertEqual(limits.probe_limits(*route), (131072, 8192))
            self.assertEqual(models.resolve()["capabilities"], {
                "source": "endpoint", "totalContextTokens": 131072, "maxOutputTokens": 8192,
            })
            with patch.dict(os.environ, {"HARNESS_BASE_URL": "https://another.example/v1"}):
                self.assertFalse(models.public()["effective"]["main"]["capabilityDiscovery"])
                self.assertEqual(self.action("capabilities")["code"], "capability_unavailable")
        self.assertEqual(catalog.requests, [("custom.example", "/v1/models")] * 2)

    def test_lower_catalogue_after_rejection_survives_saved_profile_restart(self):
        from loop.provider import OpenAICompatProvider, Msg
        endpoint = "https://custom.example/v1"
        ident = self.make_profile(endpoint, "custom-model")
        row = dict(id="custom-model", context_window=131072, max_output_tokens=8192)
        catalog = self.catalog(**{"/v1/models": {"data": [row]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        previous = models.revision()
        first = OpenAICompatProvider(max_tokens=4096)
        self.assertEqual(first.max_tokens, 4096)
        row.update(context_window=65536, max_output_tokens=2048)
        replies = [
            {"error": {"param": "max_tokens", "message": "must be at most 2048"}},
            {"choices": [{"message": {"content": "ok"}}]},
        ]
        with patch("loop.limits._open_catalogue", side_effect=catalog.open), \
                patch.object(first, "_once", side_effect=replies) as send:
            self.assertEqual(first.chat([Msg("user", "test")], []).text, "ok")
        self.assertEqual([json.loads(call.args[0].data)["max_tokens"] for call in send.call_args_list],
                         [4096, 2048])
        self.assertEqual(len(catalog.requests), 2)
        self.assertEqual(models.revision(), previous)
        reopened = OpenAICompatProvider(max_tokens=4096)
        self.assertEqual(reopened.max_tokens, 2048)
        self.assertEqual(reopened.model_capabilities["totalContextTokens"], 65536)
        self.assertEqual(OpenAICompatProvider(max_tokens=1024).max_tokens, 1024)

    def test_reduced_context_window_persists_without_changing_output_ceiling(self):
        from types import SimpleNamespace
        from loop import context_manager, provider
        from loop.context_inspection import request_owner

        ident = self.make_profile("https://custom.example/v1", "custom-model")
        catalog = self.catalog(**{"/v1/models": {"data": [
            dict(id="custom-model", context_window=131072, max_output_tokens=8192)]}})
        self.assertTrue(self.action("capabilities", ident)["ok"])
        model = provider.OpenAICompatProvider(max_tokens=8192)
        session = SimpleNamespace(context_model_limits={}, emit=lambda *args, **fields: None)
        context_manager.bind_capacity(session, model, 131072)
        error = provider.ProviderError("limit", kind="context_limit")
        error.context_limit = dict(kind="api_context_limit", limit=65536, inputTokens=60000)
        with request_owner(session, "executor"):
            revised = provider._recover_context(model, {"max_tokens": 8192}, error, 0, lambda: False)
        self.assertEqual(revised["max_tokens"], 5536)
        reopened = provider.OpenAICompatProvider(max_tokens=8192)
        self.assertEqual(reopened.max_tokens, 8192)
        self.assertEqual(reopened.model_capabilities["totalContextTokens"], 65536)
        self.assertEqual(len(catalog.requests), 1)

    def test_concurrent_rejections_share_the_updated_catalogue(self):
        from concurrent.futures import ThreadPoolExecutor

        route = ("https://custom.example/v1", "fixture", "custom-model")
        row = dict(id="custom-model", context_window=131072, max_output_tokens=8192)
        catalog = Catalog({"/v1/models": {"data": [row]}})
        with patch("loop.limits._open_catalogue", side_effect=catalog.open):
            self.assertEqual(limits.probe_limits(*route), (131072, 8192))
            row.update(context_window=65536, max_output_tokens=2048)
            with ThreadPoolExecutor(max_workers=2) as pool:
                runs = [pool.submit(limits.probe_limits, *route, rejected_output=8192) for _ in range(2)]
                self.assertEqual([r.result() for r in runs], [(65536, 2048)] * 2)
        self.assertEqual(len(catalog.requests), 2)

    def test_catalogue_reuses_both_limits_only_for_the_same_connection(self):
        cases = [
            (GROK, "first-account", "grok-4.7"),
            (GROK, "second-account", "grok-4.7"),
            (GROK, "second-account", "another-model"),
            ("https://other.example/v1", "second-account", "another-model"),
        ]
        catalog = Catalog({})
        with patch("loop.limits._open_catalogue", side_effect=catalog.open):
            for n, (endpoint, account, model) in enumerate(cases, 1):
                catalog.responses["/v1/models"] = {"data": [{
                    "id": "canonical", "aliases": [model], "context_length": 100000 * n,
                    "top_provider": {"max_completion_tokens": 10000 * n},
                }]}
                self.assertEqual(limits.probe_limits(endpoint, account, model), (100000 * n, 10000 * n))
                self.assertEqual(limits.probe_window(endpoint + "/", account, model), 100000 * n)
                self.assertEqual(len(catalog.requests), n)
            self.assertEqual(limits.probe_limits(*cases[0]), (100000, 10000))
            self.assertEqual(len(catalog.requests), len(cases))

    def test_failed_directory_is_retried_but_missing_output_is_remembered(self):
        route = (GROK, "one-account", "grok-4.7")
        row = {"id": route[-1], "max_input_tokens": 900000}
        replies = [ConnectionResetError(), BytesIO(b'{"data":[]}'),
                   BytesIO(json.dumps({"data": [row]}).encode())]
        with patch("loop.limits._open_catalogue", side_effect=replies) as get:
            self.assertEqual(limits.probe_limits(*route), (None, None))
            self.assertEqual(limits.probe_limits(*route), (None, None))
            self.assertEqual(limits.probe_limits(*route), (900000, None))
            self.assertEqual(limits.probe_limits(*route, allow_input_hint=False), (None, None))
            self.assertEqual(limits.probe_limits(*route), (900000, None))
            self.assertEqual(get.call_count, 3)

    def test_prefixed_directory_model_is_reused_across_calls(self):
        route = ("https://generativelanguage.googleapis.com/v1beta/openai", "fixture", "gemini-2.5-flash")
        catalog = Catalog({"/v1beta/openai/models": {"data": [{"id": "models/gemini-2.5-flash"}]}})
        with patch("loop.limits._open_catalogue", side_effect=catalog.open):
            for _ in range(2):
                self.assertEqual(limits.probe_limits(*route), (None, None))
            self.assertEqual(len(catalog.requests), 1)

    def test_manual_refresh_replaces_automatic_limits_even_if_output_is_no_longer_reported(self):
        ident = self.make_profile(GROK, "grok-4.7")
        route = (GROK, "fixture-metadata-key", "grok-4.7")
        row = {"id": route[-1], "context_length": 300000, "max_output_tokens": 24000}
        catalog = self.catalog(**{"/v1/models": {"data": [row]}, "/v1/language-models": {"models": []}})
        with patch("loop.limits._open_catalogue", side_effect=catalog.open) as automatic:
            self.assertEqual(limits.probe_limits(*route), (300000, 24000))
            row.pop("max_output_tokens")
            row["context_length"] = 500000
            row["top_provider"] = {"max_completion_tokens": 10000}
            self.assertTrue(self.action("capabilities", ident)["ok"])
            self.assertEqual(limits.probe_limits(*route), (500000, 10000))
            row.pop("top_provider")
            self.assertTrue(self.action("capabilities", ident)["ok"])
            self.assertEqual(limits.probe_limits(*route), (500000, None))
            self.assertEqual(automatic.call_count, 1)
            self.assertEqual(catalog.requests.count(("api.x.ai", "/v1/models")), 3)

    def test_same_session_switching_accounts_keeps_each_window_for_compaction(self):
        from types import SimpleNamespace
        from loop import context_manager, history_compaction

        session = SimpleNamespace(context_model_limits={}, context_user_limit=131072)
        for account, total in [("A", 500000), ("B", 300000), ("A", 500000)]:
            provider = SimpleNamespace(base_url=GROK, model="grok-4.7", api_key=account,
                                       model_capabilities={"totalContextTokens": total})
            cap = context_manager.capacity_for(session, provider)
            policy = history_compaction.policy(session, provider, {"max_tokens": 32000}, cap)
            self.assertEqual((cap, policy["apiWindow"], policy["threshold"]), (131072, total, 104857))

    def test_run_startup_keeps_saved_total_and_separate_input_limits(self):
        from types import SimpleNamespace
        from loop import context_manager, input_budget
        from loop.provider import OpenAICompatProvider

        with patch.object(sys, "path", sys.path.copy()):
            entry = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "run-task.py"))
        cases = (
            ("saved-total", "grok-4.7", GROK, {"totalContextTokens": 500000},
             [], 500000, 500000, 372000),
            ("probe-missing-output", "grok-4.7", GROK, {"totalContextTokens": 500000},
             [{"id": "grok-4.7", "context_length": 600000, "max_output_tokens": 32768}],
             500000, 500000, 467232),
            ("saved-total-and-output", "grok-4.7", GROK,
             {"totalContextTokens": 500000, "maxOutputTokens": 32768},
             [], 500000, 500000, 467232),
            ("input-only", "gemini-test", "https://generativelanguage.googleapis.com/v1beta/openai",
             {"maxInputTokens": 900000, "maxOutputTokens": 128000},
             [{"id": "gemini-test", "inputTokenLimit": 900000, "outputTokenLimit": 128000,
               "limits": {"max_tokens": 900000}}],
             None, 900000, 900000),
            ("unprobed-input-only", "gemini-test", "https://generativelanguage.googleapis.com/v1beta/openai",
             {}, [{"id": "gemini-test", "inputTokenLimit": 900000}], None, 1048576, 1048576),
            ("legacy-input-hint", "unclassified", "https://unclassified.example/v1", {},
             [{"id": "unclassified", "max_input_tokens": 900000}], 900000, 900000, 772000),
        )
        for label, model, endpoint, capabilities, models_reply, window, budget, effective_input in cases:
            with self.subTest(label=label):
                profile = dict(base_url=endpoint, model=model, api_key="fixture-key", capabilities=capabilities)
                with patch.object(models, "resolve", return_value=profile):
                    provider = OpenAICompatProvider()
                startup = SimpleNamespace(ctx=1048576, no_compact=True)
                catalog = Catalog({urlsplit(endpoint).path + "/models": {"data": models_reply}})
                with (patch.object(entry["CH"], "load_config", return_value={}),
                      patch.dict(os.environ, HARNESS_DATA=str(Path(os.environ["HARNESS_DATA"]) / label)),
                      patch("loop.limits._open_catalogue", side_effect=catalog.open)):
                    _, api_window, _, request_limit = entry["_prepare_run_context"](startup, provider)
                session = SimpleNamespace(context_user_limit=startup.ctx, request_context_limit=request_limit)
                context_manager.bind_capacity(session, provider, api_window)
                actual = context_manager.capacity_for(session, provider)
                actual_window = context_manager.model_window(session, provider)
                self.assertEqual((actual_window, actual), (window, budget))
                self.assertEqual(input_budget.input_limit(actual, actual_window, provider.max_tokens), effective_input)
                parsed = urlsplit(endpoint)
                complete = "totalContextTokens" in capabilities and "maxOutputTokens" in capabilities
                expected = [] if complete else [(parsed.hostname, parsed.path + "/models")]
                self.assertEqual(catalog.requests, expected)


if __name__ == "__main__":
    unittest.main()
