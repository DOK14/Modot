"""End-to-end tests for native OpenAI Responses API & Anthropic Messages API adapters."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from loop import context_inspection, model_capabilities, model_observation, models
from loop.model_catalog import PROVIDERS, model_source, request_headers
from loop.provider import Msg, OpenAICompatProvider, ProviderError
from loop import wire_protocols as WP


class _MockServer:
    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _handle(self, method: str):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length > 0 else b""
                body = None
                if raw:
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = raw.decode("utf-8", "replace")
                entry = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                owner.requests.append(entry)
                status, ctype, payload = owner.handler_fn(entry, len(owner.requests))
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.end_headers()
                self.wfile.write(payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8"))

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class WireProtocolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
        env.update({
            "HARNESS_DATA": self.tmp.name,
            "HARNESS_MODELS": str(Path(self.tmp.name) / "models.json"),
            "HARNESS_CREDS": str(Path(self.tmp.name) / "absent.env"),
            "HARNESS_PROXY": "",
        })
        self.enterContext(patch.dict(os.environ, env, clear=True))

    def _start(self, fn):
        srv = _MockServer(fn)
        self.addCleanup(srv.close)
        return srv

    def test_catalog_routes_modern_vendors_and_enables_perplexity(self):
        self.assertEqual(WP.protocol_for("https://api.openai.com/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://my-res.openai.azure.com/openai/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://api.x.ai/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://us.api.x.ai/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://api.perplexity.ai/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://api.perplexity.ai/orchestrator/v1"), WP.OPENAI_RESPONSES)
        self.assertEqual(WP.protocol_for("https://api.anthropic.com/v1"), WP.ANTHROPIC_MESSAGES)
        self.assertEqual(WP.protocol_for("https://api.deepseek.com/v1"), WP.CHAT_COMPLETIONS)
        self.assertEqual(WP.protocol_for("https://open.bigmodel.cn/api/paas/v4"), WP.CHAT_COMPLETIONS)
        self.assertEqual(WP.protocol_for("https://custom.relay.invalid/v1"), WP.CHAT_COMPLETIONS)
        self.assertEqual(
            WP.protocol_for("https://custom.relay.invalid/v1", explicit_protocol="openai_responses"),
            WP.OPENAI_RESPONSES,
        )

        pplx = next(p for p in PROVIDERS if p["id"] == "perplexity")
        self.assertTrue(pplx["runtime_supported"])
        self.assertEqual(pplx["base_url"], "https://api.perplexity.ai/v1")
        self.assertEqual(model_source("https://api.perplexity.ai/v1")["id"], "perplexity")
        self.assertEqual(model_source("https://api.perplexity.ai/orchestrator/v1")["id"], "perplexity")

        hdrs = request_headers("https://custom.relay.invalid/v1", "sk-test", wire_api=WP.ANTHROPIC_MESSAGES)
        self.assertEqual(hdrs["Authorization"], "Bearer sk-test")
        self.assertEqual(hdrs["anthropic-version"], "2026-10-21")

    def test_openai_responses_stream_reasoning_tools_and_stateless_roundtrip(self):
        def handle(req, call_no):
            self.assertEqual(req["path"], "/v1/responses")
            if call_no == 1:
                events = [
                    {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}},
                    {"type": "response.output_item.added", "output_index": 0, "item": {"id": "rs_1", "type": "reasoning", "summary": []}},
                    {"type": "response.reasoning_summary_text.delta", "output_index": 0, "item_id": "rs_1", "delta": "Checking "},
                    {"type": "response.reasoning_summary_text.delta", "output_index": 0, "item_id": "rs_1", "delta": "weather API."},
                    {
                        "type": "response.output_item.done",
                        "output_index": 0,
                        "item": {
                            "id": "rs_1",
                            "type": "reasoning",
                            "summary": [{"type": "summary_text", "text": "Checking weather API."}],
                            "encrypted_content": "enc_secret_blob_001",
                        },
                    },
                    {
                        "type": "response.output_item.added",
                        "output_index": 1,
                        "item": {"id": "fc_1", "type": "function_call", "call_id": "call_weather", "name": "get_weather"},
                    },
                    {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": '{"city":'},
                    {"type": "response.function_call_arguments.delta", "output_index": 1, "item_id": "fc_1", "delta": '"Tokyo"}'},
                    {"type": "response.function_call_arguments.done", "output_index": 1, "item_id": "fc_1", "arguments": '{"city":"Tokyo"}'},
                    {
                        "type": "response.output_item.done",
                        "output_index": 1,
                        "item": {"id": "fc_1", "type": "function_call", "call_id": "call_weather", "name": "get_weather", "arguments": '{"city":"Tokyo"}'},
                    },
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_1",
                            "status": "completed",
                            "usage": {
                                "input_tokens": 120,
                                "output_tokens": 45,
                                "total_tokens": 165,
                                "input_tokens_details": {"cached_tokens": 80},
                                "output_tokens_details": {"reasoning_tokens": 20},
                            },
                        },
                    },
                ]
            else:
                events = [
                    {"type": "response.output_text.delta", "output_index": 0, "item_id": "msg_2", "delta": "Tokyo is "},
                    {"type": "response.output_text.delta", "output_index": 0, "item_id": "msg_2", "delta": "18C."},
                    {
                        "type": "response.completed",
                        "response": {
                            "id": "resp_2",
                            "status": "completed",
                            "usage": {"input_tokens": 180, "output_tokens": 12, "total_tokens": 192},
                        },
                    },
                ]
            stream = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode("utf-8")
            return 200, "text/event-stream", stream

        srv = self._start(handle)
        with patch("loop.wire_protocols.model_source", return_value={"id": "openai", "wire_api": "openai_responses", "completion_limit_field": "max_completion_tokens"}):
            with patch("loop.model_catalog.model_source", return_value={"id": "openai", "wire_api": "openai_responses", "completion_limit_field": "max_completion_tokens"}):
                prov = OpenAICompatProvider(base_url=srv.base, api_key="sk-openai-test", model="gpt-6.1-sol", max_tokens=4096)
                prov.reasoning_effort = "high"
                tools = [{
                    "name": "get_weather",
                    "description": "Lookup city weather",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
                }]
                deltas = []
                msgs = [
                    Msg("system", "You are concise."),
                    Msg("user", [
                        {"type": "text", "text": "Weather in Tokyo?"},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                    ]),
                ]
                reply1 = prov.chat_stream(msgs, tools, on_delta=lambda k, v: deltas.append((k, v)))
                self.assertEqual(reply1.reasoning, "Checking weather API.")
                self.assertEqual(len(reply1.tool_calls), 1)
                self.assertEqual(reply1.tool_calls[0]["id"], "call_weather")
                self.assertEqual(reply1.tool_calls[0]["name"], "get_weather")
                self.assertEqual(reply1.tool_calls[0]["args"], {"city": "Tokyo"})
                self.assertEqual(reply1.finish_reason, "tool_calls")
                self.assertEqual(reply1.usage["prompt_tokens"], 120)
                self.assertEqual(reply1.usage["completion_tokens"], 45)
                self.assertEqual(reply1.usage["prompt_tokens_details"]["cached_tokens"], 80)
                self.assertEqual(reply1.usage["completion_tokens_details"]["reasoning_tokens"], 20)
                self.assertIsNotNone(reply1.provider_state)

                req1 = srv.requests[0]["body"]
                self.assertEqual(req1["store"], False)
                self.assertEqual(req1["instructions"], "You are concise.")
                self.assertEqual(req1["max_output_tokens"], 4096)
                self.assertEqual(req1["reasoning"], {"effort": "high", "summary": "auto"})
                self.assertEqual(req1["include"], ["reasoning.encrypted_content"])
                self.assertNotIn("stream_options", req1)
                self.assertEqual(req1["tools"][0]["name"], "get_weather")
                self.assertEqual(req1["input"][0]["content"][1]["type"], "input_image")

                # Turn 2: replay assistant tool call + provider_state + tool result
                from loop.provider import assistant_tool_calls
                msgs.append(Msg(
                    "assistant",
                    content=reply1.text,
                    reasoning=reply1.reasoning,
                    tool_calls=assistant_tool_calls(reply1.tool_calls, 1),
                    provider_state=reply1.provider_state,
                ))
                msgs.append(Msg("tool", '{"temp": "18C"}', tool_call_id="call_weather"))
                reply2 = prov.chat_stream(msgs, tools)
                self.assertEqual(reply2.text, "Tokyo is 18C.")
                self.assertEqual(reply2.finish_reason, "stop")

                req2_input = srv.requests[1]["body"]["input"]
                types = [item.get("type") or item.get("role") for item in req2_input]
                self.assertEqual(types, ["user", "reasoning", "function_call", "function_call_output"])
                self.assertEqual(req2_input[1]["encrypted_content"], "enc_secret_blob_001")
                self.assertEqual(req2_input[2]["call_id"], "call_weather")
                self.assertEqual(req2_input[3]["call_id"], "call_weather")

                # Switching model must NOT replay foreign encrypted_content bound to previous model.
                prov_other = OpenAICompatProvider(base_url=srv.base, api_key="sk-openai-test", model="gpt-6-astra", max_tokens=4096)
                req_other = prov_other._request(prov_other._body(msgs, tools))
                other_types = [item.get("type") or item.get("role") for item in req_other._wire_payload["input"]]
                self.assertEqual(other_types, ["user", "function_call", "function_call_output"])

    def test_openai_responses_self_heal_and_custom_relay_upgrade(self):
        def handle(req, call_no):
            if call_no == 1:
                self.assertEqual(req["path"], "/v1/chat/completions")
                return 400, "application/json", {
                    "error": {"type": "invalid_request_error", "message": "This model is only supported in v1/responses and not in v1/chat/completions."}
                }
            if call_no == 2:
                self.assertEqual(req["path"], "/v1/responses")
                return 200, "application/json", {
                    "id": "resp_ok",
                    "status": "completed",
                    "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "upgraded ok"}]}],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
                }
            raise AssertionError("unexpected extra call")

        srv = self._start(handle)
        prov = OpenAICompatProvider(base_url=srv.base, api_key="sk-relay", model="gpt-6.1-sol")
        reply = prov.chat([Msg("user", "hello")], [])
        self.assertEqual(reply.text, "upgraded ok")
        self.assertEqual([r["path"] for r in srv.requests], ["/v1/chat/completions", "/v1/responses"])

    def test_openai_responses_summary_and_include_self_heal(self):
        def handle(req, call_no):
            if call_no == 1:
                self.assertIn("summary", req["body"]["reasoning"])
                return 400, "application/json", {
                    "error": {"type": "invalid_request_error", "message": "Your organization must be verified to generate reasoning summaries."}
                }
            if call_no == 2:
                self.assertNotIn("summary", req["body"]["reasoning"])
                self.assertIn("include", req["body"])
                return 400, "application/json", {
                    "error": {"type": "invalid_request_error", "message": "Unknown parameter: include reasoning.encrypted_content"}
                }
            self.assertNotIn("include", req["body"])
            return 200, "application/json", {
                "id": "resp_3",
                "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "healed"}]}],
                "usage": {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
            }

        srv = self._start(handle)
        with patch("loop.wire_protocols.model_source", return_value={"id": "openai", "wire_api": "openai_responses"}):
            with patch("loop.model_catalog.model_source", return_value={"id": "openai", "wire_api": "openai_responses"}):
                prov = OpenAICompatProvider(base_url=srv.base, api_key="sk-org", model="gpt-6.1-sol")
                prov.reasoning_effort = "high"
                reply = prov.chat([Msg("user", "hi")], [])
                self.assertEqual(reply.text, "healed")
                self.assertEqual(len(srv.requests), 3)

    def test_anthropic_messages_stream_thinking_cache_zero_arg_tool_and_roundtrip(self):
        def handle(req, call_no):
            self.assertEqual(req["path"], "/v1/messages")
            self.assertEqual(req["headers"].get("anthropic-version"), "2026-10-21")
            self.assertEqual(req["headers"].get("authorization"), "Bearer sk-ant-test")
            body = req["body"]
            for forbidden in ("temperature", "top_p", "top_k"):
                self.assertNotIn(forbidden, body)

            if call_no == 1:
                events = [
                    ("message_start", {
                        "type": "message_start",
                        "message": {
                            "id": "msg_1",
                            "role": "assistant",
                            "content": [],
                            "usage": {
                                "input_tokens": 50,
                                "cache_read_input_tokens": 900,
                                "cache_creation_input_tokens": 50,
                                "output_tokens": 1,
                            },
                        },
                    }),
                    ("ping", {"type": "ping"}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Check status first."}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig_part_1"}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "_part_2"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "redacted_thinking", "data": "redacted_opaque_xyz"}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
                    ("content_block_start", {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_zero", "name": "ping_host", "input": {}}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 2}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 42}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
            else:
                events = [
                    ("message_start", {"type": "message_start", "message": {"id": "msg_2", "usage": {"input_tokens": 200, "output_tokens": 1}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Host is healthy."}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 8}}),
                    ("message_stop", {"type": "message_stop"}),
                ]
            stream = "".join(f"event: {ev}\ndata: {json.dumps(data)}\n\n" for ev, data in events).encode("utf-8")
            return 200, "text/event-stream", stream

        srv = self._start(handle)
        with patch("loop.wire_protocols.model_source", return_value={"id": "anthropic", "wire_api": "anthropic_messages", "version_header": "2026-10-21"}):
            with patch("loop.model_catalog.model_source", return_value={"id": "anthropic", "wire_api": "anthropic_messages", "version_header": "2026-10-21"}):
                prov = OpenAICompatProvider(base_url=srv.base, api_key="sk-ant-test", model="claude-sonnet-5-6", max_tokens=16000)
                prov.reasoning_effort = "high"
                tools = [{"name": "ping_host", "description": "Check host health", "parameters": {"type": "object", "properties": {}}}]
                msgs = [
                    Msg("system", "System instructions."),
                    Msg("user", "Check host."),
                ]
                reply1 = prov.chat_stream(msgs, tools)
                self.assertEqual(reply1.reasoning, "Check status first.")
                self.assertEqual(reply1.finish_reason, "tool_calls")
                self.assertEqual(reply1.tool_calls, [{"id": "toolu_zero", "name": "ping_host", "args": {}}])
                # Total prompt tokens must include cache_read + cache_creation!
                self.assertEqual(reply1.usage["prompt_tokens"], 1000)
                self.assertEqual(reply1.usage["prompt_tokens_details"]["cached_tokens"], 900)
                self.assertEqual(reply1.usage["prompt_tokens_details"]["cache_creation_tokens"], 50)
                self.assertEqual(reply1.usage["completion_tokens"], 42)
                self.assertEqual(reply1.usage["total_tokens"], 1042)

                req1 = srv.requests[0]["body"]
                self.assertEqual(req1["thinking"], {"type": "adaptive"})
                self.assertEqual(req1["output_config"], {"effort": "high"})
                self.assertEqual(req1["system"][-1]["cache_control"], {"type": "ephemeral"})
                self.assertEqual(req1["tools"][-1]["cache_control"], {"type": "ephemeral"})

                from loop.provider import assistant_tool_calls
                msgs.append(Msg(
                    "assistant",
                    content=reply1.text,
                    reasoning=reply1.reasoning,
                    tool_calls=assistant_tool_calls(reply1.tool_calls, 1),
                    provider_state=reply1.provider_state,
                ))
                msgs.append(Msg("tool", '{"ok": true}', tool_call_id="toolu_zero"))
                reply2 = prov.chat_stream(msgs, tools)
                self.assertEqual(reply2.text, "Host is healthy.")
                self.assertEqual(reply2.finish_reason, "stop")

                req2_msgs = srv.requests[1]["body"]["messages"]
                self.assertEqual([m["role"] for m in req2_msgs], ["user", "assistant", "user"])
                assistant_blocks = req2_msgs[1]["content"]
                self.assertEqual([b["type"] for b in assistant_blocks], ["thinking", "redacted_thinking", "tool_use"])
                self.assertEqual(assistant_blocks[0]["signature"], "sig_part_1_part_2")
                self.assertEqual(assistant_blocks[1]["data"], "redacted_opaque_xyz")
                self.assertEqual(req2_msgs[2]["content"][0]["type"], "tool_result")
                self.assertEqual(req2_msgs[2]["content"][0]["tool_use_id"], "toolu_zero")

    def test_anthropic_adaptive_falls_back_to_budget_then_omit(self):
        def handle(req, call_no):
            body = req["body"]
            if call_no == 1:
                self.assertEqual(body["thinking"], {"type": "adaptive"})
                return 400, "application/json", {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "adaptive thinking and output_config are not supported for this model"},
                }
            if call_no == 2:
                self.assertEqual(body["thinking"]["type"], "enabled")
                self.assertGreaterEqual(body["thinking"]["budget_tokens"], 1024)
                return 400, "application/json", {
                    "type": "error",
                    "error": {"type": "invalid_request_error", "message": "thinking budget_tokens is not supported on this legacy model"},
                }
            self.assertNotIn("thinking", body)
            return 200, "application/json", {
                "id": "msg_ok",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "legacy ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 4},
            }

        srv = self._start(handle)
        prov = OpenAICompatProvider(base_url=srv.base, api_key="sk-ant", model="claude-3-5-haiku", max_tokens=8192)
        prov.wire_api = WP.ANTHROPIC_MESSAGES
        prov.reasoning_effort = "medium"
        reply = prov.chat([Msg("user", "hi")], [])
        self.assertEqual(reply.text, "legacy ok")
        self.assertEqual(len(srv.requests), 3)

    def test_anthropic_capabilities_discovery_and_profile_wire_api_test_chat(self):
        caps = model_capabilities.from_model("anthropic", {
            "id": "claude-opus-5-6",
            "max_input_tokens": 1000000,
            "max_tokens": 64000,
            "capabilities": {
                "thinking": {"supported": True, "types": {"adaptive": {"supported": True}, "enabled": {"supported": False}}},
                "effort": {"supported": True, "levels": ["low", "medium", "high", "xhigh", "max"]},
            },
        })
        self.assertEqual(caps["maxInputTokens"], 1000000)
        self.assertEqual(caps["maxOutputTokens"], 64000)
        self.assertEqual(caps["reasoningEfforts"], ["none", "low", "medium", "high", "xhigh", "max"])
        self.assertTrue(caps["thinkingAdaptive"])
        self.assertFalse(caps["thinkingEnabled"])

        def handle(req, _call_no):
            if req["path"] == "/v1/responses":
                sse = (
                    'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"OK"}\n\n'
                    'event: response.completed\ndata: {"type":"response.completed","response":{"status":"completed","usage":{"input_tokens":4,"output_tokens":1}}}\n\n'
                ).encode("utf-8")
                return 200, "text/event-stream", sse
            if req["path"] == "/v1/messages":
                sse = (
                    'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":4,"output_tokens":1}}}\n\n'
                    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"OK"}}\n\n'
                    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n'
                    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
                ).encode("utf-8")
                return 200, "text/event-stream", sse
            if req["path"] == "/v1/models":
                return 404, "application/json", {"error": "not found"}
            if req["path"] == "/v1/agent/models":
                return 200, "application/json", {"data": [{"id": "perplexity/sonar-pro"}]}
            return 404, "application/json", {}

        srv = self._start(handle)
        saved = models.user_action({
            "act": "save",
            "name": "Custom Responses",
            "base_url": srv.base + "/responses",
            "api_key": "sk-custom-resp",
            "model": "gpt-6.1-sol",
            "wire_api": "openai_responses",
        })
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(models.load()["profiles"][0]["base_url"], srv.base)
        self.assertEqual(models.load()["profiles"][0]["wire_api"], "openai_responses")
        test_resp = models.user_action({"act": "test_chat", "id": saved["id"]})
        self.assertTrue(test_resp["ok"], test_resp)
        self.assertEqual(srv.requests[-1]["path"], "/v1/responses")

        test_ant = models.user_action({
            "act": "test_chat",
            "base_url": srv.base + "/messages",
            "api_key": "sk-custom-ant",
            "model": "claude-sonnet-5-6",
            "wire_api": "anthropic_messages",
        })
        self.assertTrue(test_ant["ok"], test_ant)
        self.assertEqual(srv.requests[-1]["path"], "/v1/messages")

        # Perplexity /models 404 -> automatic /agent/models fallback
        with patch("loop.models.model_source", return_value={"id": "perplexity", "name": "Perplexity", "docs_url": "https://docs.perplexity.ai"}):
            probed = models.probe(srv.base, "pplx-key")
        self.assertTrue(probed["ok"], probed)
        self.assertEqual(probed["models"], ["perplexity/sonar-pro"])

    def test_context_inspection_and_observation_privacy_for_new_protocols(self):
        resp_params = context_inspection.model_request_parameters(
            {"reasoning": {"effort": "xhigh", "summary": "auto"}, "max_output_tokens": 32768},
            protocol="openai_responses",
        )
        self.assertEqual(resp_params, {
            "protocol": "openai_responses",
            "reasoningEffort": "xhigh",
            "reasoningSummary": "auto",
            "maxOutputTokens": 32768,
        })

        ant_params = context_inspection.model_request_parameters(
            {"thinking": {"type": "adaptive"}, "output_config": {"effort": "max"}, "max_tokens": 64000},
            protocol="anthropic_messages",
        )
        self.assertEqual(ant_params, {
            "protocol": "anthropic_messages",
            "thinkingMode": "adaptive",
            "reasoningEffort": "max",
            "maxOutputTokens": 64000,
        })

        sanitized = model_observation._sanitize({
            "choices": [{"delta": {"content": "hello"}}],
            "_provider_state": {"protocol": "anthropic_messages", "blocks": [{"type": "thinking", "signature": "secret-sig"}]},
            "encrypted_content": "secret-encrypted-blob",
        }, "")
        self.assertTrue(sanitized["_provider_state"]["privateReasoning"])
        self.assertTrue(sanitized["encrypted_content"]["privateReasoning"])
        self.assertNotIn("secret-sig", json.dumps(sanitized))
        self.assertNotIn("secret-encrypted-blob", json.dumps(sanitized))


if __name__ == "__main__":
    unittest.main()
