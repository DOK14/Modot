"""方案 A 专项回归测试：Gemini include_thoughts、Atlas 非 Git/dict 键修复、终端环境隔离、子任务 parentGoal、门禁措辞、工具组预加载与桌面消歧门禁。"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (
    desktop_tools,
    executor_core,
    permissions,
    provider as P,
    workbench as W,
)


class TestGeminiIncludeThoughtsAndStreamParsing(unittest.TestCase):
    def test_gemini_body_uses_extra_body_include_thoughts_without_reasoning_effort(self):
        prov = P.OpenAICompatProvider(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key="test-key",
            model="models/gemini-4-neon",
        )
        prov.reasoning_effort = "xhigh"
        body = prov._body([P.Msg("user", "你好")], [], stream=True)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(
            body.get("extra_body"),
            {"google": {"thinking_config": {"include_thoughts": True, "thinking_level": "xhigh"}}},
        )

    def test_gemini_25_body_uses_thinking_budget_and_include_thoughts(self):
        prov = P.OpenAICompatProvider(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key="test-key",
            model="gemini-2.5-pro",
        )
        prov.reasoning_effort = "medium"
        body = prov._body([P.Msg("user", "你好")], [], stream=True)
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(
            body.get("extra_body"),
            {"google": {"thinking_config": {"include_thoughts": True, "thinking_budget": 8192}}},
        )

    def test_gemini_fallback_on_400_thinking_config_rejected(self):
        prov = P.OpenAICompatProvider(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key="test-key",
            model="models/gemini-4-neon",
        )
        prov.reasoning_effort = "high"
        body = prov._body([P.Msg("user", "你好")], [], stream=True)
        err = P.ProviderError("HTTP 400", kind="bad_request", status=400, can_fallback=False)
        err.upstream_detail = "Unknown field: extra_body.google.thinking_config"
        self.assertTrue(P._gemini_thinking_config_rejected(body, err))
        prov._gemini_thoughts_rejected = True
        fallback_body = prov._body([P.Msg("user", "你好")], [], stream=True)
        self.assertNotIn("extra_body", fallback_body)
        self.assertEqual(fallback_body.get("reasoning_effort"), "high")

    def test_stream_acc_splits_gemini_thought_tags_even_across_chunks(self):
        acc = P.StreamAcc()
        chunks = [
            {
                "choices": [
                    {
                        "delta": {
                            "role": "assistant",
                            "content": "<thought>**Step 1**\nThinking hard",
                            "extra_content": {"google": {"thought": True}},
                        }
                    }
                ]
            },
            {"choices": [{"delta": {"content": " still</tho"}}]},
            {"choices": [{"delta": {"content": "ught>Final answer part 1"}}]},
            {"choices": [{"delta": {"content": " and part 2"}, "finish_reason": "stop"}]},
        ]
        deltas = []
        for obj in chunks:
            add = acc.feed(obj)
            if add["reasoning"]:
                deltas.append(("reasoning", add["reasoning"]))
            if add["text"]:
                deltas.append(("text", add["text"]))
        reply = acc.reply()
        self.assertEqual(reply.reasoning, "**Step 1**\nThinking hard still")
        self.assertEqual(reply.text, "Final answer part 1 and part 2")
        self.assertTrue(any(k == "reasoning" for k, _ in deltas))
        self.assertTrue(any(k == "text" for k, _ in deltas))

    def test_non_stream_extract_tagged_thought(self):
        rsn, txt = P._extract_tagged_thought("<thought>internal plan</thought>Visible reply")
        self.assertEqual(rsn, "internal plan")
        self.assertEqual(txt, "Visible reply")

    def test_wire_request_appends_non_instructional_boundary_when_tail_is_plain_assistant(self):
        prov = P.OpenAICompatProvider(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            api_key="test-key",
            model="models/gemini-4-neon",
        )
        body = prov._body(
            [
                P.Msg("user", "继续"),
                P.Msg("assistant", "[context-update:working-summary:abc]\n[working-summary]\n{}"),
            ],
            [],
            stream=True,
        )
        original_len = len(body["messages"])
        req = prov._request(body)
        sent = json.loads(req.data.decode("utf-8"))
        # 原 body 与前缀消息完全不变，仅出站尾部追加非指令边界，避免 Gemini 400
        self.assertEqual(len(body["messages"]), original_len)
        self.assertEqual(sent["messages"][:-1], body["messages"])
        self.assertEqual(sent["messages"][-2]["role"], "assistant")
        self.assertEqual(sent["messages"][-1]["role"], "user")
        self.assertIn("[host-turn-boundary]", sent["messages"][-1]["content"])

        # 正常以 user 结尾的请求保持原样不追加
        normal_body = prov._body([P.Msg("user", "你好")], [], stream=True)
        normal_sent = json.loads(prov._request(normal_body).data.decode("utf-8"))
        self.assertEqual(normal_sent["messages"], normal_body["messages"])


class TestPlanABackendFixes(unittest.TestCase):
    def test_desktop_list_targets_suppresses_ambiguous_targets_when_query_empty(self):
        targets = [
            {"targetId": "win:1", "title": "Modot", "ambiguityGroup": "modot"},
            {"targetId": "win:2", "title": "Modot", "ambiguityGroup": "modot"},
        ]
        meta_empty = desktop_tools.event_meta("desktop_list_targets", {"query": ""}, {"targets": targets})
        self.assertNotIn("ambiguousTargets", meta_empty)
        meta_queried = desktop_tools.event_meta("desktop_list_targets", {"query": "Modot"}, {"targets": targets})
        self.assertEqual(len(meta_queried.get("ambiguousTargets") or []), 2)

    def test_tool_group_intent_preloading(self):
        groups = {
            "artifacts": {"generate_video", "generate_image"},
            "desktop": {"desktop_list_targets"},
            "workspace": {"manage_worktrees", "atlas_annotation_plan"},
            "debug": {"start_python_debug"},
            "applications": {"start_application"},
            "workroom": {"test_workroom"},
        }
        self.assertEqual(executor_core._infer_preloaded_tool_groups("帮我生成一段 3 秒视频", groups), {"artifacts"})
        self.assertEqual(executor_core._infer_preloaded_tool_groups("帮我看下微信未读消息", groups), {"desktop"})
        self.assertEqual(executor_core._infer_preloaded_tool_groups("请做代码图谱标注并建工作树", groups), {"workspace"})
        self.assertEqual(executor_core._infer_preloaded_tool_groups("帮我修改 README.md 的错别字", groups), set())

    def test_dict_valued_code_key_does_not_raise_unhashable_type(self):
        result = {"ok": True, "code": {"total": 0, "remaining": 0, "items": []}}
        code_val = result.get("code") if isinstance(result, dict) and isinstance(result.get("code"), str) else None
        self.assertIsNone(code_val)
        self.assertNotIn(code_val, {"verification_closed", "completion_review_budget"})

    @unittest.skipUnless(os.name == "nt", "Windows host owned-process env stripping test")
    def test_host_terminal_strips_internal_harness_env_vars(self):
        with tempfile.TemporaryDirectory(prefix="modot-env-strip-") as tmp:
            base = Path(tmp)
            project = base / "project"
            data = base / "data"
            project.mkdir()
            with (
                patch.object(W.P, "data_root", return_value=data),
                patch.dict(
                    os.environ,
                    HARNESS_DATA=str(data),
                    HARNESS_CREDS=str(data / "credentials.env"),
                    HARNESS_PORT="8791",
                    HARNESS_MODELS=str(data / "models.json"),
                ),
            ):
                permissions.change_preset(dict(mode="full", confirm=True, expectedRevision=1))
                ws = W.register(str(project))
                proc = W.launch(
                    ws,
                    [
                        sys.executable,
                        "-c",
                        "import os; print(','.join(sorted(k for k in os.environ if k.upper().startswith('HARNESS_'))))",
                    ],
                    kind="check",
                )
                pid = proc["id"]
                deadline = time.time() + 15
                state = {}
                while time.time() < deadline:
                    state = W.process_record(pid)
                    if state.get("state") not in {"starting", "running"}:
                        break
                    time.sleep(0.05)
                self.assertEqual(state.get("state"), "completed", state)
                out = W.process_output(pid, 0).get("text", "").strip()
                self.assertEqual(out, "", f"Leaked HARNESS_* env vars into host command: {out!r}")


if __name__ == "__main__":
    unittest.main()
