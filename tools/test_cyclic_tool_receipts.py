"""Legacy tool receipts retain execution facts when output contains a cycle."""

import json
import os
import unittest
from unittest.mock import patch

from loop import context_manager, private_keys, runtime
from loop.loop import run
from loop.provider import OpenAICompatProvider
from loop.session import Session
from loop.tool_results import legacy_json, project
from loop.tools import Registry, Tool
from tools.test_conversations import ConversationFixture


def recorded_result():
    return {
        "ok": True,
        "operationId": "already-executed",
        "revision": "observed-v1",
        "execution": {"executed": True, "state": "completed", "exitCode": 0},
    }


def tool_with_result(execute, *, renderer=None):
    return Tool(
        "observe_result", "Return a fixture observation", {"type": "object", "properties": {}},
        execute, zone="offflow", kind="read", readonly=True, result_renderer=renderer,
    )


class CyclicReceiptRunTests(ConversationFixture, unittest.TestCase):
    def test_legacy_loop_records_success_and_keeps_call_result_paired(self):
        status, thread = self.call("POST")
        self.assertEqual(status, 200, thread)
        directory = self.root / thread["id"]
        runtime.register(directory, os.getpid())
        session = Session(directory)
        executions = []

        def execute():
            executions.append("executed")
            result = recorded_result()
            result["extra"] = [result]
            return result

        registry = Registry().add(tool_with_result(execute))
        provider = OpenAICompatProvider(
            base_url="http://127.0.0.1:1/v1", api_key="fixture-only", model="replay",
        )
        provider.max_tokens = 1024
        requests = []
        call_id = "fixture-tool-call"
        tool_call = {"id": call_id, "type": "function",
                     "function": {"name": "observe_result", "arguments": "{}"}}

        def receive(request, should_stop=None):
            messages = json.loads(request.data)["messages"]
            context_manager.validate_pairs(messages)
            requests.append(messages)
            if len(requests) == 1:
                return {"choices": [{"message": {"tool_calls": [tool_call]}, "finish_reason": "tool_calls"}]}
            return {"choices": [{"message": {"content": "已核对工具执行"}, "finish_reason": "stop"}]}

        with patch.object(provider, "_once", side_effect=receive):
            outcome = run("记录执行结果", provider, registry, lambda: {"ok": True},
                          session=session, max_turns=2, parallel_tools=False)

        self.assertEqual(executions, ["executed"])
        self.assertEqual(outcome["status"], "success", outcome["why"])
        self.assertEqual(len(requests), 2)
        assistant_call = next(message["tool_calls"][0] for message in requests[1]
                              if message.get("tool_calls"))
        tool_message, = [message for message in requests[1] if message["role"] == "tool"]
        self.assertEqual(tool_message["tool_call_id"], assistant_call["id"])
        self.assertEqual(tool_message["tool_call_id"], call_id)
        receipt = json.loads(tool_message["content"])
        expected = recorded_result()
        self.assertEqual({key: receipt[key] for key in expected}, expected)
        self.assertEqual(receipt["_harnessProjection"]["state"], "fallback")
        self.assertNotIn("error", receipt)

        reopened = Session(directory)
        events = reopened.events()
        completed, = [row for row in events if row["act"] == "action"
                     and row.get("tool") == "observe_result" and row.get("state") == "completed"]
        tool_event, = [row for row in events if row["act"] == "tool" and row.get("tool") == "observe_result"]
        self.assertIs(tool_event["ok"], True)
        self.assertEqual(tool_event["action_id"], completed["action_id"])
        self.assertEqual(completed["impact"]["operationId"], expected["operationId"])
        self.assertEqual(completed["impact"]["revision"], expected["revision"])
        self.assertEqual(receipt["_harnessEvidence"]["actionId"], completed["action_id"])
        self.assertFalse(any(row["act"] == "error" for row in events))
        saved_message, = [message for message in reopened.load()["msgs"] if message["role"] == "tool"]
        self.assertEqual(saved_message["tool_call_id"], call_id)
        self.assertEqual(json.loads(saved_message["content"]), receipt)


class CyclicReceiptProjectionTests(unittest.TestCase):
    def test_fallback_scrubs_private_key_in_retained_execution_fact(self):
        fixture = "-----BEGIN PRIVATE KEY-----\nSYNTHETIC_TEST_PAYLOAD\n-----END PRIVATE KEY-----"
        raw = recorded_result()
        raw["execution"]["detail"] = f"before {fixture} after"
        raw["extra"] = [raw]
        result = project(tool_with_result(lambda: raw, renderer=legacy_json), raw)

        self.assertEqual(result.metadata["state"], "fallback")
        self.assertEqual(result.value["_harnessProjection"]["state"], "fallback")
        self.assertIs(result.value["ok"], True)
        self.assertEqual(result.value["operationId"], raw["operationId"])
        self.assertEqual(result.value["revision"], raw["revision"])
        self.assertEqual(result.value["execution"], {**raw["execution"],
                         "detail": f"before {private_keys.MASK} after"})
        self.assertNotIn("SYNTHETIC_TEST_PAYLOAD", json.dumps(result.value))
        self.assertIn(fixture, raw["execution"]["detail"])


if __name__ == "__main__":
    unittest.main()
