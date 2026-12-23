"""v1.1.4 专项回归测试：1M/256K/400K 上下文治理、自定义阈值、手动整理、KV Cache 指标、L0 工具精简与 3 处工具摩擦修复。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from loop import (
    code_service as CS,
    context_evidence as CE,
    context_inspection as CI,
    context_manager as CM,
    execution_policy as EP,
    executor_core as EC,
    history_compaction as HC,
    scheduled_tasks as ST,
    skills as SK,
    workbench as W,
)
from loop.session import Session
from loop.tools import Registry, Tool, default_registry


class TestV114ContextGovernance(unittest.TestCase):
    def test_execution_policy_1m_cap_and_custom_compact_percent(self):
        self.assertEqual(EP.MAX_CONTEXT_LIMIT, 1024 * 1024)
        self.assertEqual(EP.AUTO_CONTEXT_LIMIT, 256 * 1024)
        self.assertEqual(EP.defaults()["compactThresholdPercent"], 80)

        self.assertEqual(EP.validate(dict(contextLimit=1024 * 1024))["contextLimit"], 1024 * 1024)
        with self.assertRaises(W.Problem):
            EP.validate(dict(contextLimit=1024 * 1024 + 1))

        # Legacy 2M saved config clamps seamlessly down to 1M instead of failing.
        migrated = EP.saved_config({"execution": dict(EP.defaults(), contextLimit=2000000)})
        self.assertEqual(migrated["contextLimit"], 1024 * 1024)

        self.assertEqual(EP.validate(dict(compactThresholdPercent=50))["compactThresholdPercent"], 50)
        self.assertEqual(EP.validate(dict(compactThresholdPercent=95))["compactThresholdPercent"], 95)
        for bad in (49, 96, True, "80"):
            with self.assertRaises(W.Problem):
                EP.validate(dict(compactThresholdPercent=bad))

    def test_auto_capacity_256k_and_500k_400k_threshold_rules(self):
        prov_1m = SimpleNamespace(
            base_url="https://api.example/v1", api_key="k", model="m-1m",
            request_context_limit=0, model_capabilities={"totalContextTokens": 1048576},
        )
        prov_128k = SimpleNamespace(
            base_url="https://api.example/v1", api_key="k", model="m-128k",
            request_context_limit=0, model_capabilities={"totalContextTokens": 131072},
        )
        prov_unknown = SimpleNamespace(
            base_url="https://api.example/v1", api_key="k", model="m-unk",
            request_context_limit=0, model_capabilities={},
        )

        # Auto mode (contextLimit == 0): defaults to 256K, clamped by smaller model windows, unknown stays 0.
        sess_auto = SimpleNamespace(context_model_limits={}, context_user_limit=0, context_compact_percent=80)
        with patch("loop.limits.probe_window", return_value=None):
            self.assertEqual(CM.capacity_for(sess_auto, prov_1m), 256 * 1024)
            self.assertEqual(CM.capacity_for(sess_auto, prov_128k), 128 * 1024)
            self.assertEqual(CM.capacity_for(sess_auto, prov_unknown), 0)

        # Auto 256K compaction trigger = 256K * 80% = 209,715.
        pol_auto = HC.policy(sess_auto, prov_1m, {"messages": [], "max_tokens": 32768}, 256 * 1024)
        self.assertEqual(pol_auto["threshold"], int(256 * 1024 * 0.8))
        self.assertEqual(pol_auto["compactPercent"], 80)
        self.assertFalse(pol_auto["cappedAt400k"])

        # <= 500K supports customizable percentage (50%..95%).
        sess_70 = SimpleNamespace(context_model_limits={}, context_user_limit=256 * 1024, context_compact_percent=70)
        CM.bind_capacity(sess_70, prov_1m, 1048576)
        pol_70 = HC.policy(sess_70, prov_1m, {"messages": [], "max_tokens": 32768}, 256 * 1024)
        self.assertEqual(pol_70["threshold"], int(256 * 1024 * 0.7))

        sess_90 = SimpleNamespace(context_model_limits={}, context_user_limit=500 * 1024, context_compact_percent=90)
        CM.bind_capacity(sess_90, prov_1m, 1048576)
        pol_500k_90 = HC.policy(sess_90, prov_1m, {"messages": [], "max_tokens": 32768}, 500 * 1024)
        self.assertEqual(pol_500k_90["threshold"], int(500 * 1024 * 0.9))

        # > 500K (e.g. 1M) defaults to 400K AND 400K is hard ceiling even at 95%.
        for pct in (50, 80, 95):
            sess_1m = SimpleNamespace(context_model_limits={}, context_user_limit=1048576, context_compact_percent=pct)
            CM.bind_capacity(sess_1m, prov_1m, 1048576)
            pol_1m = HC.policy(sess_1m, prov_1m, {"messages": [], "max_tokens": 65536}, 1048576)
            self.assertEqual(pol_1m["threshold"], 400 * 1024, f"pct={pct}")
            self.assertTrue(pol_1m["cappedAt400k"])

        # > 500K (600K) with lower custom pct (60% -> 360K < 400K) triggers earlier safely.
        sess_600k_60 = SimpleNamespace(context_model_limits={}, context_user_limit=600000, context_compact_percent=60)
        CM.bind_capacity(sess_600k_60, prov_1m, 1048576)
        pol_600k_60 = HC.policy(sess_600k_60, prov_1m, {"messages": [], "max_tokens": 32768}, 600000)
        self.assertEqual(pol_600k_60["threshold"], 360000)
        self.assertFalse(pol_600k_60["cappedAt400k"])

    def test_usage_summary_supports_deepseek_openai_and_anthropic_cache_fields(self):
        with tempfile.TemporaryDirectory(prefix="modot-cache-usage-") as tmp:
            root = Path(tmp)
            resp_dir = root / "model-responses"
            resp_dir.mkdir()
            cases = [
                ("ds", {"prompt_tokens": 10000, "prompt_cache_hit_tokens": 9200}, 9200, 0.92),
                ("oai", {"prompt_tokens": 20000, "prompt_tokens_details": {"cached_tokens": 15000}}, 15000, 0.75),
                ("ant", {"input_tokens": 8000, "cache_read_input_tokens": 6000}, 6000, 0.75),
            ]
            for tag, usage, expected_hit, expected_rate in cases:
                sid = f"run1234-{tag}"
                snap = {"id": sid, "runId": "r" * 32, "role": "executor", "requestVersion": "v1"}
                (resp_dir / f"{sid}.json").write_text(json.dumps({
                    "version": 1, "snapshot_id": sid, "runId": "r" * 32, "role": "executor",
                    "requestVersion": "v1", "replyReturned": True, "reply": {"usage": usage},
                }), encoding="utf-8")
                summary = CE.usage_summary(root, snap)
                self.assertEqual(summary["cacheHitTokens"], expected_hit, tag)
                self.assertAlmostEqual(summary["cacheHitRate"], expected_rate, places=4)

    def test_manual_compact_folds_old_large_tools_losslessly_then_schedules_summary(self):
        from loop import context_view as CV
        from loop.context_manager import RequestBody
        from loop.provider import Msg

        with tempfile.TemporaryDirectory(prefix="modot-manual-compact-") as tmp:
            root = Path(tmp)
            tid = "thread-compact-1"
            sdir = root / "runs" / tid
            sdir.mkdir(parents=True)
            big_payload = json.dumps({"ok": True, "text": "A" * 12000, "path": "app.py"})
            msg_objs = [
                Msg("system", "sys"),
                Msg("user", "u1"),
                Msg("assistant", "", tool_calls=[{"id": "c1", "type": "function", "function": {"name": "inspect_code", "arguments": "{}"}}]),
                Msg("tool", big_payload, tool_call_id="c1"),
                Msg("assistant", "", tool_calls=[{"id": "c2", "type": "function", "function": {"name": "inspect_code", "arguments": "{}"}}]),
                Msg("tool", big_payload, tool_call_id="c2"),
                Msg("assistant", "", tool_calls=[{"id": "c3", "type": "function", "function": {"name": "inspect_code", "arguments": "{}"}}]),
                Msg("tool", big_payload, tool_call_id="c3"),
                Msg("assistant", "done"),
            ]
            # Real session.json uses Msg.dump() (includes extra tool_calls/reasoning fields).
            msgs = [m.dump() for m in msg_objs]
            (sdir / "session.json").write_text(json.dumps({"run_id": "a" * 32, "taskInput": {"id": "t1"}, "msgs": msgs}), encoding="utf-8")
            # Pre-seed an existing committed work-summary with retiredGroups and verify it is NEVER overwritten.
            sentinel_summary = json.dumps({"version": 3, "retiredGroups": [{"key": "g1"}], "checkpointId": "cp1"})
            (sdir / "context-work-summary.json").write_text(sentinel_summary, encoding="utf-8")
            fake_thread = {"id": tid, "projectId": None, "resourceSnapshot": {"resources": [], "plugins": []}}
            sv = SimpleNamespace(_resolve_sid=lambda _id: sdir)
            with (
                patch("loop.projects.conversation", return_value=fake_thread),
                patch("loop.projects.scope", return_value={"projectId": None, "resources": []}),
                patch("loop.workbench.RT.status", return_value={"active": False}),
            ):
                code1, res1 = CI.compact_route(tid, {}, sv)
                self.assertEqual(code1, 200)
                self.assertTrue(res1["ok"])
                self.assertTrue(res1["compacted"])
                # Only the oldest tool result is folded; last 2 tool results stay intact.
                self.assertEqual(res1["prunedToolResults"], 1)
                self.assertGreater(res1["savedBytes"], 5000)
                self.assertFalse(res1["scheduledSummary"])
                # Original session.json AND committed context-work-summary.json remain untouched.
                reloaded = json.loads((sdir / "session.json").read_text(encoding="utf-8"))
                self.assertEqual(len(reloaded["msgs"][3]["content"]), len(big_payload))
                self.assertEqual((sdir / "context-work-summary.json").read_text(encoding="utf-8"), sentinel_summary)
                self.assertTrue((sdir / "context-manual-prunes.json").is_file())

                # Verify context_view.project() actually applies the manual prune onto wire-format Msg.to_dict()!
                live_sess = SimpleNamespace(
                    dir=sdir,
                    task_input={"id": "t1"},
                    context_scope={"projectId": None, "plugins": []},
                    executor_core=object(),
                )
                wire = RequestBody({"messages": [m.to_dict() for m in msg_objs]}, {})
                with patch("loop.history_groups.index", return_value=[]):
                    projected = CV.project(live_sess, "executor", wire)
                self.assertLess(len(projected["messages"][3]["content"]), len(big_payload))
                self.assertIn("modelExcerpt", projected["messages"][3]["content"])
                self.assertEqual(len(projected["messages"][5]["content"]), len(big_payload))
                self.assertEqual(len(projected["messages"][7]["content"]), len(big_payload))

                # Second click sees 0 new large tools to prune -> schedules next-turn summary compaction.
                code2, res2 = CI.compact_route(tid, {}, sv)
                self.assertEqual(code2, 200)
                self.assertEqual(res2["prunedToolResults"], 0)
                self.assertTrue(res2["scheduledSummary"])
                self.assertTrue((sdir / "context-manual-compact.json").is_file())


class TestV114ToolsAndFrictions(unittest.TestCase):
    def test_skills_prompt_block_truncates_and_flattens_descriptions(self):
        with tempfile.TemporaryDirectory(prefix="modot-skills-compact-") as tmp:
            root = Path(tmp)
            sk_dir = root / "skills" / "demo-skill"
            sk_dir.mkdir(parents=True)
            long_desc = "第一句很长的说明文字\n   带着换行和多余空格   " + ("详" * 120)
            (sk_dir / "SKILL.md").write_text(f"---\nname: demo-skill\ndescription: |\n  {long_desc.replace(chr(10), chr(10) + '  ')}\n---\nBODY\n", encoding="utf-8")
            with patch.dict(os.environ, {"HARNESS_SKILLS": str(root / "skills")}):
                block = SK.prompt_block(root)
            line = next(row for row in block.splitlines() if "`demo-skill`" in row)
            self.assertNotIn("\n", line)
            desc_part = line.split("：", 1)[1]
            self.assertLessEqual(len(desc_part), 80)
            self.assertTrue(desc_part.endswith("…"))

    def test_media_group_split_and_schedule_preload_expansion(self):
        groups = {
            "artifacts": {"publish_artifact", "read_artifact", "export_artifact_to_project", "inspect_project_work"},
            "media": {"generate_image", "generate_video", "read_video_generation", "cancel_video_generation", "transform_image"},
            "schedules": {"list_scheduled_tasks", "create_scheduled_task", "delete_scheduled_task"},
        }
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我生成一张赛博朋克海报图片", groups), {"media"})
        self.assertEqual(EC._infer_preloaded_tool_groups("打开草稿与产物看看", groups), {"artifacts"})
        self.assertEqual(EC._infer_preloaded_tool_groups("再建一个 9 点检查磁盘的", groups), {"schedules"})
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我把那个定时任务删掉", groups), {"schedules"})

    def test_scheduled_plan_summary_exposes_instructions(self):
        plan = {
            "id": "p" * 32,
            "revision": 2,
            "title": "每日早报",
            "instructions": "每天早上 8 点汇总仓库改动并检查构建状态。",
            "enabled": True,
            "timing": {"kind": "daily", "time": "08:00", "timezone": "Asia/Shanghai"},
            "target": {"projectId": None},
            "authority": {"mode": "ask", "write": False, "execute": False},
        }
        summary = ST._plan_summary({"projects": {}}, plan)
        self.assertEqual(summary["instructions"], plan["instructions"])
        self.assertNotIn("instructionsTruncated", summary)

    def test_search_project_code_supports_regex_and_literal_regex_hint(self):
        with tempfile.TemporaryDirectory(prefix="modot-regex-search-") as tmp:
            root = Path(tmp)
            (root / "sample.py").write_bytes(b"alpha = 1\r\nbeta = 2\r\ngamma = 3\r\n")
            ws = {"path": str(root)}

            # Default literal search with regex metacharacters returns 0 matches + actionable hint.
            lit = CS._search_code(ws, {"query": "alpha|beta", "relative_path": "."}, lambda: False)
            self.assertEqual(lit["matches"], [])
            self.assertIn("regex=true", lit.get("hint", ""))

            # Enabling regex=True matches both lines cleanly, including `$` anchors on Windows CRLF files!
            rx = CS._search_code(ws, {"query": r"^(alpha|beta) = \d+$", "relative_path": ".", "regex": True}, lambda: False)
            self.assertEqual(len(rx["matches"]), 2)
            self.assertEqual([m["line"] for m in rx["matches"]], [1, 2])
            self.assertNotIn("hint", rx)

            # Invalid regex raises W.Problem cleanly.
            with self.assertRaises(W.Problem) as err:
                CS._search_code(ws, {"query": "[unclosed", "relative_path": ".", "regex": True}, lambda: False)
            self.assertEqual(err.exception.code, "invalid_arguments")

    def test_assess_calibrated_input_excludes_reserves_and_reduces_ascii_inflation(self):
        from loop import context_manager as CM

        body = {
            "messages": [
                {"role": "system", "content": "You are a helpful coding assistant."},
                {"role": "user", "content": "Inspect the codebase and report metrics."},
                {"role": "tool", "tool_call_id": "c1", "content": '{"files": [' + ",".join(f'"src/mod_{i}.py"' for i in range(400)) + "]}"},
            ],
            "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read a file from disk."}}],
            "max_completion_tokens": 125000,
        }
        res = CM.assess(body, 262144)
        # Legacy invariant preserved
        self.assertEqual(sum(res["breakdown"].values()), res["estimatedTotal"])
        self.assertEqual(res["reservedOutput"], 125000)
        # Calibrated input excludes 125K output reserve & 13K safety reserve AND avoids 2x ASCII inflation
        self.assertIn("estimatedInputTokens", res)
        self.assertGreater(res["estimatedInputTokens"], 500)
        self.assertLess(res["estimatedInputTokens"], 5000)
        self.assertLess(res["estimatedInputTokens"], res["inputTokens"])
        self.assertLess(res["estimatedInputTokens"] * 20, res["estimatedTotal"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
