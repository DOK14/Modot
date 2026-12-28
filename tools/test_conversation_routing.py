#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨会话派单路由、MCP 目录/超时护栏、非 Git 项目静默跳过 Worktree、复用会话提醒与中断流式正文保留回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cli_engines as CE  # noqa: E402
from loop import executor_core as EC  # noqa: E402
from loop import modot_mcp_server as MCP  # noqa: E402
from loop import shared_conversations as SC  # noqa: E402
from loop import workbench as W  # noqa: E402
from loop.engines.common import CliEngineAdapter, ir_message  # noqa: E402


class TestMcpCatalogAndWaitClamp(unittest.TestCase):
    def test_fork_conversation_precedes_create_subtask_and_guides_discussions(self) -> None:
        tools = MCP.enabled_tools(["supervision"])
        names = [t["name"] for t in tools]
        self.assertIn("modot_fork_conversation", names)
        self.assertIn("modot_create_subtask", names)
        self.assertLess(
            names.index("modot_fork_conversation"),
            names.index("modot_create_subtask"),
            "modot_fork_conversation must be advertised before modot_create_subtask",
        )

        by_name = {t["name"]: t for t in tools}
        fork_desc = by_name["modot_fork_conversation"]["description"]
        self.assertIn("开几个会话", fork_desc)
        self.assertIn("多模型讨论", fork_desc)
        self.assertIn("worktree=false", fork_desc)
        self.assertIn("modot_wait_for_conversations", fork_desc)
        self.assertIn("modot_read_conversation", fork_desc)
        self.assertIn("modot_send_to_conversation", fork_desc)
        self.assertIn("modot_create_subtask", fork_desc)

        sub_desc = by_name["modot_create_subtask"]["description"]
        self.assertIn("不显示在左侧", sub_desc)
        self.assertIn("modot_send_to_conversation", sub_desc)
        self.assertIn("2", sub_desc)
        self.assertIn("modot_fork_conversation", sub_desc)

        wait_tool = by_name["modot_wait_for_conversations"]
        wait_props = wait_tool["inputSchema"]["properties"]
        self.assertEqual(wait_props["timeout_ms"]["maximum"], 150_000)
        self.assertEqual(wait_props["conversation_ids"]["maxItems"], 8)
        self.assertIn("150", wait_tool["description"])
        self.assertIn("timedOut=true", wait_tool["description"])

    def test_mcp_server_clamps_wait_timeout_ms(self) -> None:
        captured: list[tuple[str, dict]] = []

        def fake_handler(name: str, args: dict) -> dict:
            captured.append((name, dict(args)))
            return {"ok": True, "receivedTimeoutMs": args.get("timeout_ms")}

        srv = MCP.ModotMcpServer(groups=["supervision"], call_handler=fake_handler)

        # Oversized timeout (e.g. 240s / 300s) is clamped to <= 150000ms
        res1 = srv.invoke_tool("modot_wait_for_conversations", {"conversation_ids": ["c1"], "timeout_ms": 240_000})
        self.assertEqual(res1["receivedTimeoutMs"], 150_000)

        res2 = srv.invoke_tool("modot_wait_for_conversations", {"conversation_ids": ["c1"], "timeout_ms": 300_000})
        self.assertEqual(res2["receivedTimeoutMs"], 150_000)

        # Omitted timeout defaults to 120000ms
        res3 = srv.invoke_tool("modot_wait_for_conversations", {"conversation_ids": ["c1"]})
        self.assertEqual(res3["receivedTimeoutMs"], 120_000)

        # Normal timeout within bounds passes through unchanged
        res4 = srv.invoke_tool("modot_wait_for_conversations", {"conversation_ids": ["c1"], "timeout_ms": 45_000})
        self.assertEqual(res4["receivedTimeoutMs"], 45_000)

        # JSON-RPC tools/list keeps fork before subtask
        rpc_list = srv.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        rpc_names = [t["name"] for t in rpc_list["result"]["tools"]]
        self.assertLess(rpc_names.index("modot_fork_conversation"), rpc_names.index("modot_create_subtask"))


class TestSharedConversationsRoutingAndWorktree(unittest.TestCase):
    def test_wait_for_conversations_clamps_server_side_deadline(self) -> None:
        fake_clock = [1000.0]

        def fake_monotonic() -> float:
            return fake_clock[0]

        def fake_sleep(dt: float) -> None:
            fake_clock[0] += dt

        with mock.patch.object(SC, "_pair", return_value=({"id": "child-1"}, None)), \
             mock.patch.object(SC.W, "registry", return_value={"threads": {"child-1": {"id": "child-1", "title": "Child"}}}), \
             mock.patch.object(SC.RuntimeView, "_resolve_sid", return_value=Path("fake-child-dir")), \
             mock.patch.object(SC.runtime, "status", return_value={"active": True, "state": "running", "run_id": "r1"}), \
             mock.patch.object(SC, "_latest_public_preview", return_value=None), \
             mock.patch("loop.permissions.waiting_for_run", return_value=False), \
             mock.patch.object(SC.time, "monotonic", side_effect=fake_monotonic), \
             mock.patch.object(SC.time, "sleep", side_effect=fake_sleep):
            # Pass an oversized 300s timeout; server must clamp strictly to <= 150s
            res = SC.wait_for_conversations("parent-1", ["child-1"], timeout_ms=300_000, wait_all=True)

        self.assertTrue(res["ok"])
        self.assertTrue(res["timedOut"])
        self.assertLessEqual(res["elapsedMs"], 151_000)
        self.assertGreaterEqual(res["elapsedMs"], 149_500)

    def test_relay_to_subtask_raises_actionable_403_pointing_to_fork_conversation(self) -> None:
        reg = {
            "projects": {},
            "threads": {
                "parent-1": {"id": "parent-1", "title": "Main", "projectless": True, "projectId": None},
                "child-sub": {
                    "id": "child-sub",
                    "title": "Subtask child",
                    "projectless": True,
                    "subtaskOf": {"parentId": "parent-1", "taskId": "t1", "runId": "r1"},
                },
            },
        }
        with mock.patch.object(SC.W, "registry", return_value=reg), \
             mock.patch("loop.project_download.accepts_thread", return_value=True):
            with self.assertRaises(W.Problem) as ctx:
                SC.relay("parent-1", {"conversation_id": "child-sub", "message": "继续讨论"}, None, lambda: None)

        self.assertEqual(ctx.exception.code, "conversation_not_shared")
        self.assertEqual(ctx.exception.status, 403)
        self.assertIn("一次性", ctx.exception.message)
        self.assertIn("modot_fork_conversation", ctx.exception.message)

    def test_assign_non_git_project_silently_skips_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            non_git_dir = Path(td) / "creative-project"
            non_git_dir.mkdir(parents=True, exist_ok=True)
            reg = {
                "projects": {
                    "proj-1": {
                        "id": "proj-1",
                        "name": "creative-project",
                        "resources": {
                            "res-1": {"id": "res-1", "kind": "code", "path": str(non_git_dir)},
                        },
                    }
                },
                "threads": {
                    "parent-1": {"id": "parent-1", "title": "Parent", "projectless": True, "projectId": "proj-1"},
                },
            }
            captured_create: list[dict] = []

            def fake_conv_route(method, parts, query, body, sv, **kwargs):
                if parts == ["conversations", "threads"]:
                    captured_create.append(dict(body))
                    child = {"id": "child-1", "title": body["title"], "projectId": body["projectId"]}
                    reg["threads"]["child-1"] = dict(child, projectless=True, handoffFrom=kwargs.get("handoff_origin"))
                    return 200, child
                if parts == ["conversations", "threads", "child-1", "send"]:
                    return 200, {"queued": False, "runId": "run-c1"}
                raise AssertionError(f"unexpected route: {method} {parts}")

            with mock.patch.object(SC.W, "registry", return_value=reg), \
                 mock.patch.object(SC.W, "conversation_route", side_effect=fake_conv_route), \
                 mock.patch.object(SC, "_active_supervised_children", return_value=[]), \
                 mock.patch("loop.project_download.accepts_thread", return_value=True), \
                 mock.patch("loop.permissions.allow_autonomous_cross_project", return_value=False), \
                 mock.patch("loop.permissions.authorize", return_value=None), \
                 mock.patch("loop.permissions.profile", return_value={"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": False}), \
                 mock.patch("loop.permissions.inherit_parent_permission", return_value=True), \
                 mock.patch("loop.permissions.save_new_chat_profile"), \
                 mock.patch("loop.cli_engines.resolve_engine_choice", return_value={"kind": "cli", "engine": "codex", "model": "", "effort": ""}), \
                 mock.patch("loop.managed_checkouts.switch", side_effect=AssertionError("must not create worktree on non-git project")):
                res = SC.assign(
                    "parent-1",
                    {"title": "Advisor A", "task": "Give design feedback", "engine": "codex", "worktree": True},
                    None,
                    lambda: None,
                )

            self.assertTrue(res["ok"])
            self.assertNotIn("worktree", res)
            self.assertNotIn("worktreeNotice", res)
            self.assertEqual(len(captured_create), 1)
            self.assertEqual(captured_create[0].get("worktreeMode"), "local")

    def test_assign_git_project_respects_worktree_false_and_true(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            git_dir = Path(td) / "git-project"
            (git_dir / ".git").mkdir(parents=True, exist_ok=True)
            reg = {
                "projects": {
                    "proj-g": {
                        "id": "proj-g",
                        "name": "git-project",
                        "resources": {
                            "res-g": {"id": "res-g", "kind": "code", "path": str(git_dir)},
                        },
                    }
                },
                "threads": {
                    "parent-g": {"id": "parent-g", "title": "Parent", "projectless": True, "projectId": "proj-g"},
                },
            }
            captured_create: list[dict] = []

            def fake_conv_route(method, parts, query, body, sv, **kwargs):
                if parts == ["conversations", "threads"]:
                    cid = f"child-{len(captured_create) + 1}"
                    captured_create.append(dict(body))
                    child = {"id": cid, "title": body["title"], "projectId": body["projectId"]}
                    reg["threads"][cid] = dict(child, projectless=True, handoffFrom=kwargs.get("handoff_origin"))
                    return 200, child
                return 200, {"queued": False, "runId": "run-g"}

            # Case 1: worktree=False on Git repo -> stays local, never calls managed_checkouts.switch
            with mock.patch.object(SC.W, "registry", return_value=reg), \
                 mock.patch.object(SC.W, "conversation_route", side_effect=fake_conv_route), \
                 mock.patch.object(SC, "_active_supervised_children", return_value=[]), \
                 mock.patch("loop.project_download.accepts_thread", return_value=True), \
                 mock.patch("loop.permissions.allow_autonomous_cross_project", return_value=False), \
                 mock.patch("loop.permissions.authorize", return_value=None), \
                 mock.patch("loop.permissions.profile", return_value={"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": False}), \
                 mock.patch("loop.permissions.inherit_parent_permission", return_value=True), \
                 mock.patch("loop.permissions.save_new_chat_profile"), \
                 mock.patch("loop.cli_engines.resolve_engine_choice", return_value={"kind": "cli", "engine": "codex", "model": "", "effort": ""}), \
                 mock.patch("loop.managed_checkouts.switch", side_effect=AssertionError("must not switch when worktree=False")):
                res_false = SC.assign(
                    "parent-g",
                    {"title": "Discussion", "task": "Brainstorm only", "engine": "codex", "worktree": False},
                    None,
                    lambda: None,
                )

            self.assertTrue(res_false["ok"])
            self.assertEqual(captured_create[0].get("worktreeMode"), "local")
            self.assertNotIn("worktree", res_false)
            self.assertNotIn("worktreeNotice", res_false)

            # Case 2: worktree=True on Git repo -> requests worktreeMode="auto" and invokes managed_checkouts.switch
            wt_calls: list[dict] = []

            def fake_switch(thread, primary, op, sv):
                wt_calls.append(dict(op))
                return {
                    "current": "wt-1",
                    "items": [{"id": "wt-1", "name": op["name"], "branch": "wt/coder", "path": str(git_dir / "wt1")}],
                }

            with mock.patch.object(SC.W, "registry", return_value=reg), \
                 mock.patch.object(SC.W, "conversation_route", side_effect=fake_conv_route), \
                 mock.patch.object(SC, "_active_supervised_children", return_value=[]), \
                 mock.patch("loop.project_download.accepts_thread", return_value=True), \
                 mock.patch("loop.permissions.allow_autonomous_cross_project", return_value=False), \
                 mock.patch("loop.permissions.authorize", return_value=None), \
                 mock.patch("loop.permissions.profile", return_value={"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": False}), \
                 mock.patch("loop.permissions.inherit_parent_permission", return_value=True), \
                 mock.patch("loop.permissions.save_new_chat_profile"), \
                 mock.patch("loop.cli_engines.resolve_engine_choice", return_value={"kind": "cli", "engine": "codex", "model": "", "effort": ""}), \
                 mock.patch.object(SC.projects, "scope", return_value={"resources": [{"id": "res-g", "kind": "code", "path": str(git_dir)}]}), \
                 mock.patch("loop.managed_checkouts.switch", side_effect=fake_switch):
                res_true = SC.assign(
                    "parent-g",
                    {"title": "Coder", "task": "Implement feature", "engine": "codex", "worktree": True},
                    None,
                    lambda: None,
                )

            self.assertTrue(res_true["ok"])
            self.assertEqual(captured_create[1].get("worktreeMode"), "auto")
            self.assertEqual(len(wt_calls), 1)
            self.assertEqual(res_true["worktree"]["branch"], "wt/coder")


class TestCliPreambleResumedReminderAndStopText(unittest.TestCase):
    def test_runtime_preamble_prioritizes_fork_conversation_and_discussion_loop(self) -> None:
        preamble = CE.build_runtime_context_preamble("agy", "conv-1", is_supervised_child=False)
        self.assertIn("modot_fork_conversation", preamble)
        self.assertIn("modot_create_subtask", preamble)
        self.assertLess(
            preamble.index("modot_fork_conversation"),
            preamble.index("modot_create_subtask"),
        )
        for token in (
            "modot_list_engines",
            "modot_wait_for_conversations",
            "timeout_ms<=150000",
            "modot_read_conversation",
            "modot_send_to_conversation",
            "worktree=false",
        ):
            self.assertIn(token, preamble)

        child_preamble = CE.build_runtime_context_preamble("agy", "conv-child", is_supervised_child=True)
        self.assertNotIn("modot_fork_conversation", child_preamble)
        self.assertIn("max_depth=1", child_preamble)

    def test_resumed_collab_reminder_triggers_on_discussion_prompts_only(self) -> None:
        positives = [
            "再换换风格，你要不去找找文字mad？或者开几个会话，让其他几家agent或者api给你一些意见，你们一起讨论一下吧",
            "我的意思是直接让你在这个项目里新建几个会话然后直接开始内部讨论",
            "让多模型讨论一下这个架构方案",
            "开 3 个会话分别问下其他引擎意见",
            "Please open 3 conversations to discuss design alternatives",
        ]
        for prompt in positives:
            rem = CE._build_resumed_collab_reminder(prompt, is_supervised_child=False)
            self.assertIn("modot_fork_conversation", rem, f"Expected reminder for: {prompt}")
            self.assertIn("modot_send_to_conversation", rem)
            self.assertIn("modot_create_subtask", rem)
            self.assertIn("timeout_ms<=150000", rem)
            # Never trigger for supervised child
            self.assertEqual(CE._build_resumed_collab_reminder(prompt, is_supervised_child=True), "")

        negatives = [
            "帮我修改 README.md 的拼写错误",
            "看看这个报错栈怎么修",
            "帮我跑一下单元测试",
            "不要新建会话，直接在这个会话里修改",
        ]
        for prompt in negatives:
            self.assertEqual(
                CE._build_resumed_collab_reminder(prompt, is_supervised_child=False),
                "",
                f"Did not expect reminder for: {prompt}",
            )

    def test_run_cli_turn_injects_resumed_reminder_when_resuming_discussion_turn(self) -> None:
        seen_prompts: list[str] = []

        class DummyAdapter(CliEngineAdapter):
            engine_id = "dummy"

            def build_command(self, exe_path, *, prompt, **kwargs):
                seen_prompts.append(prompt)
                return [sys.executable, "-c", "print('ok')"], None

            def parse_line(self, raw_line: str):
                return [ir_message("ok", delta=False)] if raw_line.strip() else []

        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(CE, "detect_executable", return_value=(sys.executable, "mock")), \
                 mock.patch.object(CE, "get_adapter", return_value=DummyAdapter()), \
                 mock.patch.object(CE, "load_config", return_value={"engines": {}, "customEngines": []}), \
                 mock.patch.dict(os.environ, {"MODOT_CLI_WARM_DISABLED": "1"}, clear=False):
                CE.run_cli_turn(
                    engine_id="dummy",
                    prompt="在这个项目里新建几个会话然后直接开始内部讨论",
                    cwd=td,
                    conversation_id="conv-r1",
                    run_id="run-r1",
                    resume_session_id="ext-sess-123",
                )
                CE.run_cli_turn(
                    engine_id="dummy",
                    prompt="把 README.md 里的错别字改一下",
                    cwd=td,
                    conversation_id="conv-r1",
                    run_id="run-r2",
                    resume_session_id="ext-sess-123",
                )

        self.assertEqual(len(seen_prompts), 2)
        self.assertIn("[Modot 多会话协同提醒]", seen_prompts[0])
        self.assertIn("modot_fork_conversation", seen_prompts[0])
        self.assertEqual(seen_prompts[1], "把 README.md 里的错别字改一下")

    class StreamAdapter(CliEngineAdapter):
        engine_id = "codex"

        def parse_line(self, raw_line: str):
            obj = json.loads(raw_line)
            return [ir_message(obj["text"], delta=obj["delta"])]

    def test_streamed_text_preserved_when_stopped_after_early_final_message(self) -> None:
        state = CE._CliTurnState(
            engine_id="codex",
            adapter=self.StreamAdapter(),
            eff_model="test-model",
            resume_session_id="",
            started_at=0.0,
        )
        preamble = "先读两套抽帧并开始整理完整报告。"
        state.consume_line(json.dumps({"delta": True, "text": preamble}))
        state.consume_line(json.dumps({"delta": False, "text": preamble}))
        long_report = "完整深度分析报告：" + ("细节段落。" * 800)
        for i in range(0, len(long_report), 100):
            state.consume_line(json.dumps({"delta": True, "text": long_report[i : i + 100]}))

        # Stopped before final non-delta arrives -> must keep the full streamed report, not the short preamble
        out_stopped = CE._resolve_cli_text_output(
            state.final_message,
            state.message_chunks,
            state.chunks_after_final,
            stopped=True,
        )
        self.assertEqual(out_stopped, f"{preamble}\n\n{CE._INCOMPLETE_REPLY_MARKER}\n{long_report}")

    def test_stop_status_does_not_replace_legacy_stream(self) -> None:
        long_report = "完整深度分析报告：" + ("细节段落。" * 800)
        # Even if a tiny non-delta fragment arrived after long chunks before stop, stopped keeps fuller streamed text
        out_short_final_on_stop = CE._resolve_cli_text_output(
            "已中断",
            [long_report],
            [],
            stopped=True,
        )
        self.assertEqual(out_short_final_on_stop, long_report)
        state = CE._CliTurnState(
            engine_id="codex", adapter=CE.CodexAdapter(), eff_model="test-model",
            resume_session_id="", started_at=0.0,
        )
        state.record_message_event({"text": long_report, "delta": True})
        state.record_message_event({"text": "已中断", "delta": False})
        self.assertEqual(state.export_messages()[0]["text"], long_report)
        self.assertEqual(CE._resolve_cli_text_output(
            state.final_message, state.message_chunks, state.chunks_after_final,
            segments=state.message_segments, stopped=True,
        ), long_report)

    def test_completed_stream_selects_authoritative_final(self) -> None:
        # Normal completed multi-step turn: short step-1 preamble + full step-2 non-delta answer -> clean final_message
        step2_answer = "最终结论与改动清单：" + ("条目说明。" * 80)
        state2 = CE._CliTurnState(
            engine_id="codex",
            adapter=self.StreamAdapter(),
            eff_model="test-model",
            resume_session_id="",
            started_at=0.0,
        )
        state2.consume_line(json.dumps({"delta": True, "text": "先检查代码。"}))
        state2.consume_line(json.dumps({"delta": False, "text": "先检查代码。"}))
        state2.consume_line(json.dumps({"delta": True, "text": step2_answer}))
        state2.consume_line(json.dumps({"delta": False, "text": step2_answer}))
        out_normal = CE._resolve_cli_text_output(
            state2.final_message,
            state2.message_chunks,
            state2.chunks_after_final,
            stopped=False,
        )
        self.assertEqual(out_normal, step2_answer)

        # Normal completed multi-step turn: >600-char earlier commentary + concise final delta=False answer
        # Must return ONLY the authoritative final answer without gluing earlier commentary
        long_commentary = "第一步排查过程说明：" + ("排查细节记录。" * 100)
        self.assertGreater(len(long_commentary), 600)
        concise_final = "已完成修复并通过全部 12 项测试。"
        state3 = CE._CliTurnState(
            engine_id="codex",
            adapter=self.StreamAdapter(),
            eff_model="test-model",
            resume_session_id="",
            started_at=0.0,
        )
        state3.consume_line(json.dumps({"delta": True, "text": long_commentary}))
        state3.consume_line(json.dumps({"delta": False, "text": long_commentary}))
        state3.consume_line(json.dumps({"delta": True, "text": concise_final}))
        state3.consume_line(json.dumps({"delta": False, "text": concise_final}))
        out_concise_final = CE._resolve_cli_text_output(
            state3.final_message,
            state3.message_chunks,
            state3.chunks_after_final,
            stopped=False,
        )
        self.assertEqual(out_concise_final, concise_final)

        # Stopped when after_txt is only a tiny fragment after a much longer prior final_message
        long_step1 = "第一阶段完整分析：" + ("内容。" * 200)
        out_tiny_after = CE._resolve_cli_text_output(
            long_step1,
            [long_step1, "继续"],
            ["继续"],
            stopped=True,
        )
        self.assertGreaterEqual(len(out_tiny_after), len(long_step1))


class TestExecutorCoreHistoryPreload(unittest.TestCase):
    def test_preload_history_matches_natural_multi_session_prompts(self) -> None:
        groups = {
            "history": {"fork_conversation", "send_to_conversation", "wait_for_conversations"},
            "desktop": {"desktop_list_targets"},
            "artifacts": {"read_artifact"},
            "workspace": {"manage_worktrees"},
            "schedules": {"create_scheduled_task"},
            "media": {"generate_image"},
            "plugins": {"inspect_plugin_tools"},
        }
        positives = [
            "再换换风格，或者开几个会话，让其他几家agent或者api给你一些意见，你们一起讨论一下吧",
            "我的意思是直接让你在这个项目里新建几个会话然后直接开始内部讨论",
            "开 3 个会话探讨不同视觉方案",
            "让多模型讨论一下最优实现",
            "组织一次内部会诊给出建议",
        ]
        for text in positives:
            self.assertIn(
                "history",
                EC._infer_preloaded_tool_groups(text, groups),
                f"Expected history preload for: {text}",
            )

        negatives = [
            "帮我修改 README.md 的拼写",
            "让我们讨论一下这个函数的返回值",
            "打开网页看一下 docs.python.org",
            "不要新建会话，也不要内部讨论",
        ]
        for text in negatives:
            self.assertNotIn(
                "history",
                EC._infer_preloaded_tool_groups(text, groups),
                f"Unexpected history preload for: {text}",
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
