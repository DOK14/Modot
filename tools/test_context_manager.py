"""Capacity metadata is diagnostic; compaction must not repeat side effects."""
import unittest
from loop.context_manager import RequestBody, assess
from loop.compact import compact, TOOL_NOTE
from loop.provider import Msg


class ContextManagerTests(unittest.TestCase):
    def test_tools_and_output_are_included_without_mutating_request(self):
        body = dict(messages=[dict(role="user", content="检查登录")], max_tokens=2048)
        base = assess(body, 20000)
        more = assess(dict(body, tools=[dict(function=dict(description="tool" * 2000))]), 20000)
        self.assertGreater(more["toolTokens"], base["toolTokens"])
        self.assertGreater(more["estimatedTotal"], base["estimatedTotal"])
        self.assertEqual(more["reservedOutput"], 2048)
        self.assertNotIn("tools", body)

    def test_unknown_capacity_and_unbounded_output_are_not_reported_safe(self):
        self.assertEqual(assess(dict(messages=[]))["state"], "unknown")
        self.assertEqual(assess(dict(messages=[]), 20000)["state"], "unknown")
        self.assertEqual(assess(dict(messages=[], max_tokens=4096), 4096)["state"], "pressure")

    def test_no_sensitive_request_content_in_metadata(self):
        import json
        result = assess(dict(messages=[dict(role="user", content="private-marker")],
                             model="private-model", max_tokens=1000), 20000)
        self.assertNotIn("private", json.dumps(result))

    def test_breakdown_counts_only_present_spans_and_reconciles_to_total(self):
        import json
        message = Msg("user", '继续 C\n验收 "只读"\n项目范围',
                      context_parts=[("task", "继续 C"), ("agreement", '验收 "只读"'),
                                     ("resources", "项目范围"), ("memoryFacts", "未注入")])
        saved = message.dump()
        self.assertNotIn("context_parts", saved)
        restored = Msg.load(saved)
        self.assertNotIn("context_spans", restored.to_dict())
        body = RequestBody(dict(messages=[restored.to_dict()], max_tokens=512),
                           {0: restored.context_parts})
        estimate = assess(body, 20000)
        self.assertEqual(sum(estimate["breakdown"].values()), estimate["estimatedTotal"])
        for key in ("task", "agreement", "resources"):
            self.assertGreater(estimate["breakdown"][key], 0)
        self.assertNotIn("memoryFacts", estimate["breakdown"])
        self.assertNotIn("项目范围", json.dumps(estimate, ensure_ascii=False))

    def test_image_transport_is_reserved_separately_without_removing_image(self):
        url = "data:image/png;base64," + "A" * 2000000
        body = dict(messages=[dict(role="user",content=[dict(type="image_url",image_url=dict(url=url))])],max_tokens=4096)
        result = assess(body, 1000000)
        self.assertEqual(result["imageCount"], 1)
        self.assertGreaterEqual(result["imageTokens"], 8192)
        self.assertLess(result["estimatedTotal"], 1000000)
        self.assertEqual(body["messages"][0]["content"][0]["image_url"]["url"], url)

    def test_repeated_compaction_retains_identity_and_tool_pair(self):
        import json
        messages = [Msg("assistant", tool_calls=[dict(id="call_1", type="function",
                    function=dict(name="write_project_file", arguments="{}"))]),
                    Msg("tool", json.dumps(dict(ok=True, text="x" * 3000,
                       _harnessEvidence=dict(actionId="a", runId="r"))), tool_call_id="call_1")]
        original = messages[1].content
        once, _ = compact(messages, dict(keep_tool=0))
        twice, _ = compact(once, dict(keep_tool=0))
        self.assertEqual(once[1].content, twice[1].content)
        self.assertEqual(twice[1].tool_call_id, "call_1")
        self.assertEqual(json.loads(twice[1].content)["_harnessEvidence"]["actionId"], "a")
        self.assertEqual(messages[1].content, original)
        self.assertNotIn("重新调用工具", TOOL_NOTE)


if __name__ == "__main__":
    unittest.main()
