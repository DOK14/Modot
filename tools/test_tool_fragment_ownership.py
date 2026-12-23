"""工具参数分片无法归属时，在执行前重试同一请求。"""
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from loop.loop import run
from loop.provider import OpenAICompatProvider, stream_reply
from loop.tools import Registry, Tool


def _two_calls(*, second_index=0, identified_tails=False):
    fragments = [
        {"index": 0, "id": "id-A", "function": {"name": "tool_A", "arguments": '{"value":"'}},
        {"index": second_index, "id": "id-B", "function": {"name": "tool_B", "arguments": '{"value":"'}},
        {"index": 0, "function": {"arguments": '1"}'}},
        {"index": second_index, "function": {"arguments": '2"}'}},
    ]
    if identified_tails:
        fragments[2]["id"] = "id-A"
        fragments[3]["id"] = "id-B"
    choices = [{"delta": {"tool_calls": [part]}} for part in fragments]
    choices[-1]["finish_reason"] = "tool_calls"
    return _sse(choices)


def _sse(choices):
    return b"".join(b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"
                    for choice in choices) + b"data: [DONE]\n\n"


class ToolFragmentOwnershipTests(unittest.TestCase):
    def test_ambiguous_tails_retry_before_either_tool_runs(self):
        replies = iter([
            _two_calls(),
            _two_calls(identified_tails=True),
            _sse([{"delta": {"content": "finished"}, "finish_reason": "stop"}]),
        ])
        requests, executed, before_request = [], [], []

        def respond(request, **kwargs):
            requests.append(json.loads(request.data))
            before_request.append(sorted(executed))
            return BytesIO(next(replies))

        registry = Registry()
        schema = {"type": "object", "properties": {"value": {"type": "string"}},
                  "required": ["value"], "additionalProperties": False}
        for name in ("tool_A", "tool_B"):
            def record(value, tool=name):
                executed.append((tool, value))
                return {"ok": True}
            registry.add(Tool(name, "Record a value", schema, record, "offflow", kind="read", readonly=True))

        provider = OpenAICompatProvider(base_url="http://127.0.0.1/v1", api_key="fixture", model="fixture")
        with patch("urllib.request.OpenerDirector.open", side_effect=respond):
            result = run("Record two values", provider, registry, lambda: {"ok": True},
                         max_turns=2, on_delta=lambda *args: None)

        expected = [("tool_A", "1"), ("tool_B", "2")]
        self.assertEqual(before_request, [[], [], expected])
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(sorted(executed), expected)
        self.assertEqual(result["status"], "success")

    def test_distinct_indices_or_explicit_ids_resolve_interleaved_tails(self):
        for options in ({"second_index": 1}, {"identified_tails": True}):
            with self.subTest(**options):
                reply = stream_reply(BytesIO(_two_calls(**options)), strict=True)
                self.assertEqual(reply.tool_calls, [
                    {"id": "id-A", "name": "tool_A", "args": {"value": "1"}},
                    {"id": "id-B", "name": "tool_B", "args": {"value": "2"}},
                ])


if __name__ == "__main__":
    unittest.main()
