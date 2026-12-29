"""M1 tests: External official CLI engines, Modot Local MCP server, and cross-engine supervision."""

from __future__ import annotations

import base64
import http.server
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _git_exe() -> str:
    bundled = Path(r"C:\Users\dev\\AppData\Local\Programs\Modot Preview\resources\app.asar.unpacked\git\cmd\git.exe")
    if bundled.is_file():
        return str(bundled)
    return "git"


class TestCliEngineAdaptersAndRunner(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir()
        self._env_patch = mock.patch.dict(os.environ, {"HARNESS_DATA_DIR": str(self.data_root), "MODOT_DATA_DIR": str(self.data_root)})
        self._env_patch.start()
        from loop import paths
        self._data_patch = mock.patch.object(paths, "data_root", return_value=self.data_root)
        self._data_patch.start()

    def tearDown(self):
        self._data_patch.stop()
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_codex_agy_workbuddy_ir_parsing_and_lossless_fallback(self):
        from loop import cli_engines as CE

        codex = CE.CodexAdapter()
        ev1 = codex.parse_line(json.dumps({"type": "thread.started", "thread_id": "th_123"}))
        self.assertEqual(ev1[0]["type"], "session")
        self.assertEqual(ev1[0]["sessionId"], "th_123")

        ev2 = codex.parse_line(json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "已完成重构"},
        }))
        self.assertEqual(ev2[0]["type"], "message")
        self.assertEqual(ev2[0]["text"], "已完成重构")

        ev3 = codex.parse_line(json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 1200, "output_tokens": 340, "cached_input_tokens": 500},
        }))
        self.assertEqual(ev3[0]["type"], "usage")
        self.assertEqual(ev3[0]["inputTokens"], 1200)
        self.assertEqual(ev3[0]["cachedTokens"], 500)

        ev_unknown = codex.parse_line(json.dumps({"type": "future.exotic.event", "payload": 42}))
        self.assertEqual(ev_unknown[0]["type"], "step")
        self.assertEqual(ev_unknown[0]["kind"], "raw")

        agy = CE.AgyAdapter()
        a_ev = agy.parse_line(json.dumps({"type": "thought", "text": "先检查 Diff", "conversation_id": "conv_agy_1"}))
        self.assertEqual({e["type"] for e in a_ev}, {"session", "thought"})
        a_tool = agy.parse_line(json.dumps({"type": "tool_use", "name": "modot_inspect_conversation_diff", "input": {"conversation_id": "c1"}}))
        self.assertEqual(a_tool[0]["type"], "step")
        self.assertEqual(a_tool[0]["kind"], "read")
        # 官方 `agy --output-format stream-json` 事件包：init / step_update / result
        a_init = agy.parse_line(json.dumps({
            "event": "init",
            "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
            "init": {"cwd": "/repo", "tools": ["run_command"], "permission_mode": "request-review"},
        }))
        self.assertEqual(a_init[0]["type"], "session")
        self.assertEqual(a_init[0]["sessionId"], "c3b66b04-872b-4fbe-a3a4-058a026ef20a")
        a_su_tool = agy.parse_line(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
                "step_index": 2,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"command": "pytest"},
            },
        }))
        self.assertTrue(any(e["type"] == "step" and e["kind"] == "run" and e["state"] == "running" for e in a_su_tool))
        a_su_msg = agy.parse_line(json.dumps({
            "event": "step_update",
            "step_update": {
                "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
                "step_index": 3,
                "state": "DONE",
                "step_type": "agent_response",
                "text_delta": "已完成审查。",
            },
        }))
        self.assertTrue(any(e["type"] == "message" and e["delta"] and e["text"] == "已完成审查。" for e in a_su_msg))
        a_res = agy.parse_line(json.dumps({
            "event": "result",
            "result": {
                "conversation_id": "c3b66b04-872b-4fbe-a3a4-058a026ef20a",
                "status": "SUCCESS",
                "response": "已完成审查。\n",
                "usage": {"input_tokens": 10418, "output_tokens": 589, "thinking_tokens": 551, "cache_read_tokens": 8113},
            },
        }))
        self.assertTrue(any(e["type"] == "message" and not e["delta"] for e in a_res))
        u_ev = next(e for e in a_res if e["type"] == "usage")
        self.assertEqual(u_ev["inputTokens"], 10418)
        self.assertEqual(u_ev["cachedTokens"], 8113)
        self.assertEqual(u_ev["reasoningTokens"], 551)

        wb = CE.WorkBuddyAdapter()
        w_ev = wb.parse_line("这是一段纯文本回答")
        self.assertEqual(w_ev[0]["type"], "message")
        self.assertTrue(w_ev[0]["delta"])

    def test_run_cli_turn_streams_ir_and_collects_git_worktree_diff(self):
        from loop import cli_engines as CE

        repo = self.tmp / "repo"
        repo.mkdir()
        git = _git_exe()
        subprocess.run([git, "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
        (repo / "hello.py").write_text("print('v1')\n", encoding="utf-8")
        subprocess.run([git, "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        # Mock CLI script (executed via .cmd on Windows or python script via custom generic engine)
        mock_py = self.tmp / "mock_cli.py"
        mock_py.write_text(
            "import json, sys, pathlib\n"
            "p = pathlib.Path('hello.py')\n"
            "p.write_text(\"print('v2')\\nprint('extra')\\n\", encoding='utf-8')\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'ext_sid_001'}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'reasoning', 'text': '正在修改 hello.py'}}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': '已把 hello.py 升级到 v2'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 100, 'output_tokens': 50}}), flush=True)\n",
            encoding="utf-8",
        )
        wrapper = self.tmp / "mock_codex.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")

        cfg = CE.load_config()
        cfg["engines"]["codex"]["executablePath"] = str(wrapper)
        CE.save_config(cfg)

        seen_ir = []
        with mock.patch("shutil.which", side_effect=lambda name: git if name == "git" else None):
            res = CE.run_cli_turn(
                engine_id="codex",
                prompt="升级 hello.py",
                cwd=str(repo),
                conversation_id="conv_test_1",
                run_id="run_test_1",
                model="gpt-5.4",
                effort="medium",
                on_ir=seen_ir.append,
                timeout_sec=30.0,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["externalSessionId"], "ext_sid_001")
        self.assertIn("升级到 v2", res["text"])
        self.assertEqual(res["usage"]["inputTokens"], 100)
        self.assertEqual(res["usage"]["outputTokens"], 50)
        self.assertTrue(any(e["type"] == "thought" for e in seen_ir))
        self.assertTrue(res["diff"]["available"])
        self.assertEqual(res["diff"]["filesChanged"], 1)
        self.assertGreaterEqual(res["diff"]["added"], 2)
        self.assertGreaterEqual(res["diff"]["removed"], 1)

    def test_build_subprocess_env_prepends_cli_dir_and_codex_local_sessions_ro(self):
        from loop import cli_engines as CE

        fake_bin = self.tmp / "custom-cli-dir"
        fake_bin.mkdir()
        exe = fake_bin / "codex.exe"
        exe.write_bytes(b"")
        env = CE.ensure_subprocess_env(str(exe))
        first_entry = env["PATH"].split(os.pathsep)[0]
        self.assertEqual(os.path.normcase(first_entry), os.path.normcase(str(fake_bin)))

        fake_home = self.tmp / "home"
        codex_dir = fake_home / ".codex"
        sess_dir = codex_dir / "sessions" / "2026" / "12"
        sess_dir.mkdir(parents=True)
        sid = "11111111-2222-3333-4444-555555555555"
        rollout = sess_dir / f"rollout-2026-12-19-{sid}.jsonl"
        rollout.write_text(
            json.dumps({"payload": {"role": "user", "content": [{"type": "text", "text": "帮我看下路由"}]}}) + "\n"
            + json.dumps({"payload": {"role": "assistant", "content": [{"type": "text", "text": "已经排查完成"}]}}) + "\n",
            encoding="utf-8",
        )
        (codex_dir / "session_index.jsonl").write_text(
            json.dumps({"id": sid, "thread_name": "排查路由", "cwd": str(self.tmp), "updated_at": "2026-12-19T12:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        db = sqlite3.connect(codex_dir / "state_5.sqlite")
        db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, updated_at REAL, rollout_path TEXT, git_branch TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?)", (sid, "排查路由(DB)", str(self.tmp), 1797650000.0, str(rollout), "main"))
        db.commit()
        db.close()

        with mock.patch.object(Path, "home", return_value=fake_home):
            adapter = CE.CodexAdapter()
            rows = adapter.list_local_sessions(limit=10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], sid)
            self.assertEqual(rows[0]["title"], "排查路由(DB)")
            self.assertEqual(rows[0]["branch"], "main")
            preview = adapter.read_local_session_preview(sid)
            self.assertTrue(preview["ok"])
            self.assertEqual(preview["messageCount"], 2)
            self.assertIn("排查完成", preview["messages"][-1]["text"])

    def test_agy_adapter_official_flags_workspace_mcp_cleanup_auth_models_and_sessions(self):
        """验证 AgyAdapter 严格对齐官方 agy CLI 文档：无 --mcp-config、工作区 .agents/mcp_config.json 临时注入与还原、login --status、models 纯文本与 conversations/acp 列举。"""
        from loop import cli_engines as CE

        agy = CE.AgyAdapter()
        # 1. 官方 auth 子命令
        self.assertEqual(agy.official_auth_command("agy.exe", "login"), ["agy.exe", "login"])
        self.assertEqual(agy.official_auth_command("agy.exe", "logout"), ["agy.exe", "logout"])

        # 2. build_command 绝不传 --mcp-config；使用工作区 .agents/mcp_config.json 且退出后原样还原
        ws_empty = self.tmp / "ws_empty"
        ws_empty.mkdir()
        hooks: list = []
        argv, stdin_txt = agy.build_command(
            "agy.exe",
            prompt="检查仓库",
            cwd=str(ws_empty),
            model="gemini-4-neon",
            effort="high",
            permission_mode="workspace",
            mcp_bridge_cmd=[sys.executable, "-m", "loop.modot_mcp_server"],
            mcp_bridge_env={"MODOT_MCP_TOKEN": "tok_xyz"},
            cleanup_hooks=hooks,
        )
        self.assertIsNone(stdin_txt)
        self.assertNotIn("--mcp-config", argv)
        self.assertIn("--mode", argv)
        self.assertIn("auto", argv)
        self.assertNotIn("accept-edits", argv)
        self.assertIn("--sandbox", argv)
        cfg_file = ws_empty / ".agents" / "mcp_config.json"
        self.assertTrue(cfg_file.is_file())
        loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(loaded["mcpServers"]["modot"]["env"]["MODOT_MCP_TOKEN"], "tok_xyz")
        # 执行清理钩子后临时文件与新建空目录 .agents/ 均被彻底移除
        for hk in hooks:
            hk()
        self.assertFalse(cfg_file.exists())
        self.assertFalse((ws_empty / ".agents").exists())

        # 若工作区已有自定义 .agents/mcp_config.json，合并注入后须原样还原用户配置
        ws_existing = self.tmp / "ws_existing"
        (ws_existing / ".agents").mkdir(parents=True)
        existing_cfg = ws_existing / ".agents" / "mcp_config.json"
        orig_text = json.dumps({"mcpServers": {"user_db": {"command": "npx", "args": ["db"]}}}, indent=2)
        existing_cfg.write_text(orig_text, encoding="utf-8")
        hooks2: list = []
        agy.build_command(
            "agy.exe",
            prompt="任务",
            cwd=str(ws_existing),
            mcp_bridge_cmd=[sys.executable, "-m", "loop.modot_mcp_server"],
            mcp_bridge_env={"MODOT_MCP_TOKEN": "tok_2"},
            cleanup_hooks=hooks2,
        )
        merged = json.loads(existing_cfg.read_text(encoding="utf-8"))
        self.assertIn("user_db", merged["mcpServers"])
        self.assertIn("modot", merged["mcpServers"])
        for hk in hooks2:
            hk()
        self.assertEqual(existing_cfg.read_text(encoding="utf-8"), orig_text)

        # 3. `agy models` 不传 --json，且能解析纯文本模型列表
        called_cmds: list[list[str]] = []

        def fake_quick(cmd, **_kw):
            called_cmds.append(list(cmd))
            if "models" in cmd:
                return 0, "Available models:\n  * gemini-4-neon  Gemini Neon\n    gemini-helium  Gemini Helium\n", ""
            if "login" in cmd and "--status" in cmd:
                return 0, "Authenticated as dev@example.com\n", ""
            if "conversations" in cmd and "list" in cmd:
                table = (
                    "Saved conversations: 2 (total 102.9 MB)\n\n"
                    "ID                                    SIZE     MODIFIED          STATUS  TITLE\n"
                    "3c587aa5-f234-4b1e-9d04-3a1f8c2b9e41  81.3 MB  2026-11-20 14:30  idle    API cleanup\n"
                    "0f6f107f-c720-4c9a-8e12-7d4b1f9a2c08  21.6 MB  2026-11-20 14:32  active  Fix cache miss\n"
                )
                return 0, table, ""
            return 1, "", ""

        with mock.patch.object(CE, "_run_quick_cmd", side_effect=fake_quick):
            models = agy.list_models("agy.exe")
            self.assertEqual([m["id"] for m in models], ["gemini-4-neon", "gemini-helium"])
            self.assertNotIn("--json", called_cmds[0])

            auth = agy.check_auth_status("agy.exe")
            self.assertIsNotNone(auth)
            self.assertTrue(auth["authenticated"])

            # 4. list_local_sessions：ACP 返回空/不可用时自动走官方 `agy conversations list`
            with mock.patch.object(CE, "_agy_acp_list_sessions", return_value=None):
                sessions = agy.list_local_sessions(exe_path="agy.exe", limit=10)
            self.assertEqual(len(sessions), 2)
            self.assertEqual(sessions[0]["id"], "3c587aa5-f234-4b1e-9d04-3a1f8c2b9e41")
            self.assertEqual(sessions[0]["title"], "API cleanup")
            self.assertEqual(sessions[0]["source"], "agy_conversations_list")

        # 5. `agy acp` 协议（initialize + session/list）端到端测试
        mock_acp_py = self.tmp / "mock_agy_acp.py"
        mock_acp_py.write_text(
            "import json, sys\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    m = msg.get('method')\n"
            "    if m == 'initialize':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'agentCapabilities': {'sessionCapabilities': {'list': {}}}}}), flush=True)\n"
            "    elif m == 'session/list':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': {'sessions': [{'sessionId': 'acp-sid-1', 'title': 'ACP 聊天', 'cwd': '/c%3A/Users/dev/proj', 'updatedAt': '2026-12-19T12:00:00Z'}]}}), flush=True)\n"
            "        break\n",
            encoding="utf-8",
        )
        acp_cmd = self.tmp / "mock_agy.cmd"
        acp_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{mock_acp_py}"\r\n', encoding="utf-8")
        acp_rows = agy.list_local_sessions(exe_path=str(acp_cmd), limit=10)
        self.assertEqual(len(acp_rows), 1)
        self.assertEqual(acp_rows[0]["id"], "acp-sid-1")
        self.assertEqual(acp_rows[0]["source"], "agy_acp")
        self.assertEqual(acp_rows[0]["title"], "ACP 聊天")
        if os.name == "nt":
            self.assertEqual(acp_rows[0]["cwd"], "c:/Users/dev/proj")

    def test_codex_resume_flags_models_cache_auth_and_session_cleanup_plus_workbuddy_and_agy_tabs(self):
        from loop import cli_engines as CE

        codex = CE.CodexAdapter()
        # 1. `codex exec resume` 不带 `-s`，所有选项放在 SESSION_ID 之前，空模型不传 `-m`
        r_argv, r_stdin = codex.build_command(
            "codex.exe",
            prompt="继续看这个文件",
            cwd=str(self.tmp),
            model="",
            effort="high",
            permission_mode="workspace",
            resume_session_id="01a27cf9-254d-70a3-960a-000000000001",
        )
        self.assertEqual(r_stdin, "继续看这个文件")
        self.assertNotIn("-s", r_argv)
        self.assertNotIn("-m", r_argv)
        self.assertEqual(r_argv[:3], ["codex.exe", "exec", "resume"])
        self.assertIn('sandbox_mode="workspace-write"', r_argv)
        self.assertEqual(r_argv[-2:], ["01a27cf9-254d-70a3-960a-000000000001", "-"])

        r_full, _ = codex.build_command(
            "codex.exe",
            prompt="全权限续跑",
            cwd=str(self.tmp),
            model="default",
            permission_mode="full",
            resume_session_id="sid_full",
        )
        self.assertNotIn("-s", r_full)
        self.assertNotIn("-m", r_full)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", r_full)
        self.assertEqual(r_full[-2:], ["sid_full", "-"])

        # 2. Codex `list_models` 只读 config.toml + models_cache.json，`check_auth_status` 走 `codex login status`
        fake_home = self.tmp / "codex_home_test"
        codex_dir = fake_home / ".codex"
        sess_dir = codex_dir / "sessions" / "2026" / "12"
        sess_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text('model = "gpt-6-luna"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8")
        (codex_dir / "models_cache.json").write_text(json.dumps({
            "models": [
                {"slug": "gpt-6-luna", "display_name": "GPT-6-Luna", "visibility": "list"},
                {"slug": "gpt-5.6-luna", "display_name": "GPT-5.6-Luna", "visibility": "list"},
                {"slug": "codex-auto-review", "display_name": "Auto Review", "visibility": "hide"},
            ]
        }), encoding="utf-8")

        sid = "01a27cf9-254d-70a3-960a-111122223333"
        rollout = sess_dir / f"rollout-2026-12-19-{sid}.jsonl"
        rollout.write_text(
            "\n".join([
                json.dumps({"payload": {"role": "user", "content": "# AGENTS.md instructions\n<INSTRUCTIONS>\n规则"}}),
                json.dumps({"payload": {"role": "user", "content": "<environment_context>\nfoo"}}),
                json.dumps({"payload": {"role": "user", "content": "[Modot 宿主协作环境说明]\n- 说明\n\n帮我检查登录接口报错"}}),
                json.dumps({"payload": {"role": "assistant", "content": "已找到根因。"}}),
            ]) + "\n",
            encoding="utf-8",
        )
        (codex_dir / "session_index.jsonl").write_text(
            json.dumps({"id": sid, "thread_name": sid, "cwd": r"\\?\C:\Users\dev\repo", "updated_at": "2026-12-19T12:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(Path, "home", return_value=fake_home):
            models = codex.list_models("codex.exe")
            self.assertEqual(models[0]["id"], "")
            self.assertIn("gpt-6-luna", models[0]["label"])
            self.assertEqual([m["id"] for m in models[1:]], ["gpt-6-luna", "gpt-5.6-luna"])

            rows = codex.list_local_sessions(limit=5)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["cwd"], r"C:\Users\dev\repo")
            self.assertEqual(rows[0]["title"], "帮我检查登录接口报错")

            preview = codex.read_local_session_preview(sid)
            self.assertTrue(preview["ok"])
            self.assertEqual(preview["cwd"], r"C:\Users\dev\repo")
            self.assertEqual(preview["messageCount"], 2)
            self.assertEqual(preview["messages"][0]["text"], "帮我检查登录接口报错")
            self.assertEqual(preview["messages"][1]["text"], "已找到根因。")

        with mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "Logged in using ChatGPT\n", "")):
            auth = codex.check_auth_status("codex.exe")
            self.assertIsNotNone(auth)
            self.assertTrue(auth["authenticated"])
            self.assertIn("ChatGPT", auth["detail"])

        # 3. `agy models` 制表符输出解析（同时保留 id/label 与内嵌思考档位元数据）
        agy_parsed = CE._parse_agy_models_output(
            "gemini-4-neon-high\tGemini Neon (High)\n"
            "gemini-4-carbon-high\tGemini Carbon (High)\n"
        )
        self.assertEqual(
            [{"id": m["id"], "label": m["label"]} for m in agy_parsed],
            [
                {"id": "gemini-4-neon-high", "label": "Gemini Neon (High)"},
                {"id": "gemini-4-carbon-high", "label": "Gemini Carbon (High)"},
            ],
        )
        self.assertTrue(all(m.get("effortEmbedded") and m.get("embeddedEffort") == "high" for m in agy_parsed))

        # 4. WorkBuddyAdapter 完整标志（stream-json / effort / permission-mode / -y，且 prompt 走 stdin 防 cmd.exe 截断多行）
        wb = CE.WorkBuddyAdapter()
        wb_argv, wb_stdin = wb.build_command(
            "codebuddy.exe",
            prompt="第一行\n生成测试",
            cwd=str(self.tmp),
            model="deep-model",
            effort="high",
            permission_mode="full",
            resume_session_id="wb_sid_1",
        )
        self.assertEqual(wb_stdin, "第一行\n生成测试")
        self.assertIn("--output-format", wb_argv)
        self.assertIn("stream-json", wb_argv)
        self.assertIn("--effort", wb_argv)
        self.assertIn("high", wb_argv)
        self.assertIn("--permission-mode", wb_argv)
        self.assertIn("bypassPermissions", wb_argv)
        self.assertIn("-y", wb_argv)
        self.assertNotIn("第一行\n生成测试", wb_argv)

        # 5. run_cli_turn 对重复 error + turn.failed 去重
        dup_py = self.tmp / "dup_err_cli.py"
        dup_py.write_text(
            "import json, sys\n"
            "print(json.dumps({'type': 'error', 'message': 'Model unsupported'}), flush=True)\n"
            "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'Model unsupported'}}), flush=True)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        dup_cmd = self.tmp / "dup_codex.cmd"
        dup_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{dup_py}"\r\n', encoding="utf-8")
        cfg = CE.load_config()
        cfg["engines"]["codex"]["executablePath"] = str(dup_cmd)
        CE.save_config(cfg)
        seen_att = []
        res = CE.run_cli_turn(
            engine_id="codex",
            prompt="hi",
            cwd=str(self.tmp),
            conversation_id="c_dup",
            run_id="r_dup",
            on_ir=lambda ev: seen_att.append(ev) if ev.get("type") == "attention" else None,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(len(seen_att), 1)
        self.assertEqual(res["error"], "Model unsupported")

    def test_agy_effort_guard_structured_quota_rich_tool_ir_and_config_cache_fastpath(self):
        from loop import cli_engines as CE

        agy = CE.AgyAdapter()
        # 1. 模型名已带档位后缀时绝不传 --effort，注入 workspace MCP 时附带 --no-server
        ws = self.tmp / "ws_agy_effort"
        ws.mkdir()
        hooks: list = []
        argv, _ = agy.build_command(
            "agy.exe",
            prompt="检查",
            cwd=str(ws),
            model="gemini-4-neon-high",
            effort="max",
            mcp_bridge_cmd=[sys.executable, "-m", "loop.modot_mcp_server"],
            mcp_bridge_env={"MODOT_MCP_TOKEN": "t1", "PYTHONPATH": str(REPO_ROOT)},
            cleanup_hooks=hooks,
        )
        self.assertNotIn("--effort", argv)
        self.assertIn("--no-server", argv)
        for hk in hooks:
            hk()

        # 2. 结构化 `agy usage --json` 额度解析（Gemini / Claude 两组 + 重置倒计时）
        fake_usage = json.dumps({
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "description": "Gemini Neon / Carbon",
                            "buckets": [
                                {"id": "g-w", "window": "weekly", "remaining_fraction": 0.99, "reset_time": "2099-01-01T00:00:00Z"},
                                {"id": "g-5h", "window": "5h", "remaining_fraction": 0.97, "reset_time": "2099-01-01T00:00:00Z"},
                            ],
                        }
                    ]
                },
            },
        })
        with mock.patch.object(CE, "_run_quick_cmd", return_value=(0, fake_usage, "")):
            q = agy.query_quota("agy.exe")
        self.assertTrue(q["available"])
        self.assertEqual(len(q["groups"]), 1)
        self.assertEqual(q["groups"][0]["buckets"][0]["remainingPercent"], 99)
        self.assertEqual(q["groups"][0]["buckets"][1]["label"], "5 小时额度")
        self.assertTrue(q["groups"][0]["buckets"][0]["resetIn"])

        # 3. 丰富结构化工具 IR（tool / args / 干净标题）与噪音过滤
        agy_step = agy.parse_line(json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 5,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "Get-ChildItem -Force"}, "output": "ok\n"},
            },
        }))
        self.assertEqual(agy_step[0]["tool"], "run_command")
        self.assertEqual(agy_step[0]["args"], {"CommandLine": "Get-ChildItem -Force"})
        self.assertIn("Get-ChildItem -Force", agy_step[0]["title"])
        self.assertEqual(agy_step[0]["detail"], "ok\n")

        codex = CE.CodexAdapter()
        self.assertEqual(codex.parse_line(json.dumps({"type": "turn.started"})), [])
        self.assertEqual(codex.parse_line(json.dumps({"type": "item.completed", "item": {"type": "error", "message": "Model metadata for `x` not found."}})), [])
        cx_cmd = codex.parse_line(json.dumps({
            "type": "item.completed",
            "item": {
                "id": "c1",
                "type": "command_execution",
                "command": '"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command "dir"',
                "exit_code": 0,
                "aggregated_output": "hello.py",
            },
        }))
        self.assertEqual(cx_cmd[0]["tool"], "run_command")
        self.assertEqual(cx_cmd[0]["title"], "运行命令：dir")
        self.assertEqual(cx_cmd[0]["detail"], "hello.py")

        wb = CE.WorkBuddyAdapter()
        wb_sys = wb.parse_line(json.dumps({"type": "system", "subtype": "init", "session_id": "wb_99"}))
        self.assertEqual(wb_sys, [{"type": "session", "sessionId": "wb_99"}])
        self.assertEqual(wb.parse_line(json.dumps({"type": "system", "subtype": "usage_update"})), [])

        # 4. 修改默认模型不清空探针缓存（设置切换极速响应）
        with CE._PROBE_CACHE_LOCK:
            CE._PROBE_CACHE["codex:"] = (time.monotonic(), {
                "id": "codex", "name": "Codex CLI", "installed": True,
                "executablePath": "codex.exe", "executableDir": ".",
                "inProcessPath": True, "inUserPath": True, "version": "0.1",
                "models": [{"id": "", "label": "默认"}, {"id": "gpt-6-luna", "label": "GPT-6-Luna"}],
                "localSessionsCount": 1,
            })
        with mock.patch.object(CE, "detect_executable", side_effect=AssertionError("should use cached probe when only defaultModel changes")):
            with mock.patch.object(CE, "probe_engine", wraps=CE.probe_engine):
                # 仅验证 codex 缓存命中且 defaultModel 被实时叠加
                cfg = CE.load_config()
                cfg["engines"]["codex"]["defaultModel"] = "gpt-6-luna"
                CE.save_config(cfg)
                probed = CE.probe_engine("codex", force=False)
                self.assertEqual(probed["defaultModel"], "gpt-6-luna")


class TestModotLocalMcpServerStdio(unittest.TestCase):
    def test_mcp_stdio_initialize_list_filter_and_image_call(self):
        received = []
        tiny_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.headers.get("X-Modot-Mcp-Token"), body))
                if body.get("tool") == "desktop_observe":
                    payload = {"ok": True, "window": "WeChat", "imageBase64": tiny_png_b64, "mimeType": "image/png"}
                else:
                    payload = {"ok": True, "echo": body.get("tool"), "args": body.get("arguments")}
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            env = dict(
                os.environ,
                MODOT_MCP_URL=f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call",
                MODOT_MCP_TOKEN="tok_test_123",
                MODOT_MCP_GROUPS="supervision,desktop",
                MODOT_MCP_CONVERSATION_ID="conv_parent_1",
            )
            proc = subprocess.Popen(
                [sys.executable, str(REPO_ROOT / "loop" / "modot_mcp_server.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            )

            def rpc(msg):
                proc.stdin.write(json.dumps(msg) + "\n")
                proc.stdin.flush()
                if "id" in msg:
                    return json.loads(proc.stdout.readline())
                return None

            init_resp = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "modot-local-mcp")

            list_resp = rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            names = {tool["name"] for tool in list_resp["result"]["tools"]}
            self.assertIn("modot_fork_conversation", names)
            self.assertIn("desktop_observe", names)
            self.assertNotIn("modot_atlas_show_graph", names)  # atlas 未启用

            call_resp = rpc({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "desktop_observe", "arguments": {"target": "WeChat"}},
            })
            content = call_resp["result"]["content"]
            self.assertFalse(call_resp["result"]["isError"])
            self.assertEqual(content[0]["type"], "text")
            self.assertEqual(content[1]["type"], "image")
            self.assertEqual(content[1]["mimeType"], "image/png")
            self.assertEqual(content[1]["data"], tiny_png_b64)
            self.assertEqual(received[0][0], "tok_test_123")

            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()
        finally:
            srv.shutdown()
            srv.server_close()


class TestMcpTokensAndSupervisionGuardrails(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.data_root = self.tmp / "data"
        self.data_root.mkdir()
        self.runs_dir = self.data_root / "runs"
        self.runs_dir.mkdir()
        from loop import paths, workbench as W
        self._patches = [
            mock.patch.object(paths, "data_root", return_value=self.data_root),
            mock.patch.object(W, "home", return_value=self.data_root / "workbench"),
        ]
        for p in self._patches:
            p.start()
        (self.data_root / "workbench").mkdir(parents=True, exist_ok=True)

        class _FakeSv:
            def __init__(self, runs):
                self.runs = runs
                self.sent = []

            def _resolve_sid(self, sid):
                d = self.runs / sid
                return d if d.is_dir() else None

            def _start(self, text, cwd="", blank=True, reserved_sid=None):
                sid = reserved_sid or f"s_{len(list(self.runs.iterdir())) + 1}"
                d = self.runs / sid
                d.mkdir(parents=True, exist_ok=True)
                return 200, {"session": sid}

            def _continue(self, d, text, **kw):
                self.sent.append((d.name, text, kw))
                return 200, {"ok": True, "runId": "run_mock_1"}

        self.sv = _FakeSv(self.runs_dir)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_mcp_token_lifecycle_and_group_blocking(self):
        from loop import cli_engines as CE

        tok = CE.issue_run_mcp_token("conv_1", run_id="run_1", groups=["supervision"])
        ctx = CE.authorize_mcp_token(tok)
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["conversationId"], "conv_1")

        # 禁用能力组拦截
        denied = CE.dispatch_mcp_call(ctx, {"tool": "modot_atlas_show_graph", "arguments": {}}, self.sv)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["code"], "group_disabled")

        # 进程退出后撤销 token
        CE.revoke_run_mcp_token(conversation_id="conv_1")
        self.assertIsNone(CE.authorize_mcp_token(tok))

    def test_cross_engine_supervision_guardrails_diff_takeover_and_rework(self):
        from loop import workbench as W, shared_conversations as SC, permissions

        # 1. 创建项目目录（初始化 Git 仓库）
        repo = self.tmp / "proj_repo"
        repo.mkdir()
        git = _git_exe()
        subprocess.run([git, "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run([git, "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

        # 2. 创建父会话（绑定 AGY 引擎）与一个无项目父会话
        code, parent = W.conversation_route(
            "POST",
            ["conversations", "threads"],
            {},
            {"title": "AGY 总控", "workFolder": True, "engineBinding": {"kind": "cli", "engine": "agy", "model": "gemini-3.1-pro"}},
            self.sv,
        )
        self.assertEqual(code, 200)
        self.assertEqual(parent["engineBinding"]["engine"], "agy")

        # 3. 切换引擎接口与人工接管接口
        code, updated = W.conversation_route(
            "POST",
            ["conversations", "threads", parent["id"], "engine"],
            {},
            {"kind": "cli", "engine": "codex", "model": "gpt-5.4", "effort": "high"},
            self.sv,
        )
        self.assertEqual(code, 200)
        self.assertEqual(updated["engineBinding"]["engine"], "codex")
        self.assertEqual(updated["engineBinding"]["effort"], "high")

        # 4. 父会话跨引擎派发子会话（start=False 避免触发真实 subprocess）
        with mock.patch.object(permissions, "authorize", return_value="grant_1"):
            res = SC.assign(
                parent["id"],
                {"title": "Codex 写后端", "task": "实现 API", "engine": "codex", "model": "gpt-5.4", "effort": "high", "start": False},
                self.sv,
                lambda: None,
            )
        self.assertTrue(res["ok"])
        child_id = res["conversationId"]
        self.assertEqual(res["engineBinding"]["engine"], "codex")

        # 5. 防套娃护栏（max_depth = 1）：子会话不能再调用 assign 派生孙会话
        with mock.patch.object(permissions, "authorize", return_value="grant_2"):
            with self.assertRaises(W.Problem) as ctx_err:
                SC.assign(child_id, {"title": "孙会话", "task": "嵌套派单", "start": False}, self.sv, lambda: None)
        self.assertEqual(ctx_err.exception.code, "recursion_blocked")

        # 6. 返工计数（rework=True）
        with mock.patch.object(permissions, "authorize", return_value="grant_3"):
            with mock.patch.object(W, "conversation_route", return_value=(200, {"runId": "r2", "queued": False})):
                rel = SC.relay(
                    parent["id"],
                    {"conversation_id": child_id, "message": "补一下异常处理", "rework": True},
                    self.sv,
                    lambda: None,
                )
        self.assertTrue(rel["ok"])
        self.assertEqual(rel["reworkCount"], 1)
        self.assertEqual(W.registry()["threads"][child_id]["reworkCount"], 1)

        # 7. 用户人工接管后，监督器 relay 必须被拦截（409 supervisor_paused）
        code, tk = W.conversation_route("POST", ["conversations", "threads", child_id, "takeover"], {}, {"paused": True}, self.sv)
        self.assertEqual(code, 200)
        self.assertTrue(tk["supervisorPaused"])
        with mock.patch.object(permissions, "authorize", return_value="grant_4"):
            with self.assertRaises(W.Problem) as pause_err:
                SC.relay(parent["id"], {"conversation_id": child_id, "message": "再改改"}, self.sv, lambda: None)
        self.assertEqual(pause_err.exception.code, "supervisor_paused")

        # 8. inspect_diff 对真实 Git 仓库返回精确增删统计并回写 lastDiffSummary
        (repo / "app.py").write_text("x = 2\ny = 3\n", encoding="utf-8")
        W.change_registry(lambda reg: reg["threads"][child_id].__setitem__("workResource", {"id": "wr1", "path": str(repo)}))
        with mock.patch("shutil.which", side_effect=lambda name: git if name == "git" else None):
            diff_res = SC.inspect_diff(parent["id"], child_id)
        self.assertTrue(diff_res["ok"])
        self.assertTrue(diff_res["available"])
        self.assertEqual(diff_res["filesChanged"], 1)
        self.assertEqual(diff_res["added"], 2)
        self.assertEqual(diff_res["removed"], 1)
        self.assertEqual(W.registry()["threads"][child_id]["lastDiffSummary"]["added"], 2)

        # 9. wait_for_conversations 对静止子会话零延迟唤醒返回
        with mock.patch.object(SC, "RuntimeView", return_value=self.sv):
            w_res = SC.wait_for_conversations(parent["id"], [child_id], timeout_ms=2000, wait_all=True)
        self.assertTrue(w_res["ok"])
        self.assertFalse(w_res["timedOut"])
        self.assertEqual(len(w_res["statuses"]), 1)
        self.assertEqual(w_res["statuses"][0]["reworkCount"], 1)
        self.assertTrue(w_res["statuses"][0]["supervisorPaused"])

    def test_cli_context_windows_non_git_snapshot_diff_native_change_ranges_and_mcp_fixes(self):
        from loop import change_history as CH
        from loop import change_ranges as CR
        from loop import cli_engines as CE
        from loop import execution_policy as EP
        from loop import projects as P
        from loop import shared_conversations as SC
        from loop import workbench as W

        # 1. 各家 CLI 上下文窗口解析与 promptTokens 精确计算（不重复加 cached）
        wb = CE.WorkBuddyAdapter()
        wb_evs = wb.parse_line(json.dumps({
            "type": "result",
            "result": "完成",
            "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 2000, "output_tokens": 120},
            "modelUsage": {"hy4flash-free": {"inputTokens": 1000, "outputTokens": 120, "cacheReadInputTokens": 2000, "cacheCreationInputTokens": 500, "contextWindow": 960000, "maxOutputTokens": 64000}},
        }))
        wb_u = next(e for e in wb_evs if e["type"] == "usage")
        self.assertEqual(wb_u["promptTokens"], 3500)
        self.assertEqual(wb_u["cachedTokens"], 2000)
        self.assertEqual(wb_u["contextWindow"], 960000)
        self.assertEqual(wb_u["maxOutputTokens"], 64000)

        codex = CE.CodexAdapter()
        cx_evs = codex.parse_line(json.dumps({
            "type": "turn.completed",
            "usage": {"input_tokens": 180090, "cached_input_tokens": 152057, "output_tokens": 230},
        }))
        cx_u = next(e for e in cx_evs if e["type"] == "usage")
        self.assertEqual(cx_u["promptTokens"], 180090)
        self.assertEqual(cx_u["cachedTokens"], 152057)

        agy = CE.AgyAdapter()
        ag_evs = agy.parse_line(json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": "ok", "usage": {"input_tokens": 21687, "cache_read_tokens": 40621, "output_tokens": 300, "thinking_tokens": 900}},
        }))
        ag_u = next(e for e in ag_evs if e["type"] == "usage")
        self.assertEqual(ag_u["promptTokens"], 62308)
        self.assertEqual(ag_u["cachedTokens"], 40621)
        self.assertEqual(agy.resolve_context_window("gemini-4-neon-high")[0], 1_000_000)
        self.assertEqual(agy.resolve_context_window("claude-opus-5.5-high")[0], 200_000)

        # 2. 非 Git 普通会话工作目录前后快照对比（忽略 .agents 与 会话记录.md）并写入原生 change_history -> change_ranges.run_summary
        work_dir = self.tmp / "non_git_conv_work"
        work_dir.mkdir(parents=True)
        (work_dir / "existing.md").write_text("line1\nline2\n", encoding="utf-8")
        (work_dir / "会话记录.md").write_text("# 会话记录\nv1\n", encoding="utf-8")
        before = CE.snapshot_workspace_files(work_dir)
        (work_dir / "会话日志总结.md").write_text("# 总结\n第一条\n第二条\n", encoding="utf-8")
        (work_dir / "existing.md").write_text("line1\nline2-edited\nline3\n", encoding="utf-8")
        (work_dir / "会话记录.md").write_text("# 会话记录\nv2\n", encoding="utf-8")
        (work_dir / ".agents").mkdir(exist_ok=True)
        (work_dir / ".agents" / "mcp_config.json").write_text("{}", encoding="utf-8")
        after = CE.snapshot_workspace_files(work_dir)
        diff = CE.diff_workspace_snapshots(before, after, work_dir)
        self.assertTrue(diff["available"])
        self.assertEqual(diff["source"], "workspace_snapshot")
        changed_paths = [c["path"] for c in diff["changes"]]
        self.assertEqual(changed_paths, ["existing.md", "会话日志总结.md"])
        self.assertNotIn("会话记录.md", changed_paths)
        self.assertNotIn(".agents/mcp_config.json", changed_paths)

        # 注册普通会话工作目录并核对 change_ranges.run_summary() 原生可读
        _, conv = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "普通非Git目录测试"}, self.sv)
        cid = conv["id"]
        work_res = {"id": "wr_nongit", "kind": "code", "name": "会话目录", "path": str(work_dir), "permission": "read", "write": True, "execute": True}
        def _bind_work(reg):
            th = reg["threads"][cid]
            th["workResource"] = work_res
            th["resourceIds"] = [work_res["id"]]
            th["resourceSnapshot"] = {"resources": [dict(work_res)]}
        W.change_registry(_bind_work)
        ws_obj = W.register(str(work_dir))
        rec = CH.record_external_cli_changes(
            cid, work_res, ws_obj,
            run_id="run_cli_nongit_1", action_id="act_cli_1",
            engine="workbuddy", model="deepseek-v4.1-flash",
            files_diff=diff["changes"],
        )
        self.assertIsNotNone(rec)
        summary = CR.run_summary(cid, "run_cli_nongit_1", 0)
        self.assertEqual(summary["fileCount"], 2)
        self.assertFalse(summary["incomplete"])
        self.assertEqual([f["path"] for f in summary["files"]], ["existing.md", "会话日志总结.md"])
        self.assertEqual(summary["totals"]["additions"], 5)
        self.assertEqual(summary["totals"]["deletions"], 1)

        # 3. execution_policy.view() 自动修复子任务写入的局部 execution-runs 记录，避免前端「运行设置读取失败」
        run_dir = self.sv._resolve_sid(cid)
        ec_dir = run_dir / "execution-runs"
        ec_dir.mkdir(parents=True, exist_ok=True)
        W.RT.register(run_dir, os.getpid(), policy="workspace")
        rt_rid = W.RT.read(run_dir)["run_id"]
        (ec_dir / f"{rt_rid}.json").write_text(json.dumps({
            "runId": rt_rid,
            "config": {"crew": "l0", "purpose": "execute", "modelCalls": 0},
            "spent": 0,
            "allocations": {"sub1": {"limit": 0, "used": 0, "terminal": True}},
        }), encoding="utf-8")
        ev_view = EP.view(cid, self.sv)
        self.assertEqual(ev_view["current"]["state"], "available")
        self.assertEqual(ev_view["current"]["config"]["revision"], 1)
        self.assertIn("usedCalls", ev_view["current"])

        # 4. 父会话可读取/等待自己派发的 subtaskOf 子任务（不再 403）
        _, sub_conv = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "一次性子任务"}, self.sv)
        sub_id = sub_conv["id"]
        W.change_registry(lambda reg: reg["threads"][sub_id].__setitem__("subtaskOf", {"parentId": cid, "taskId": "t1", "runId": rt_rid}))
        src_row, _ = SC._pair(cid, sub_id, inherited=False, cross_project=False)
        self.assertEqual(src_row["id"], sub_id)

        # 5. modot_write_memory / modot_inspect_plugin_tools / modot_list_engines 精简回执
        auth = {"conversationId": cid, "runId": rt_rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}
        mem_res = CE.dispatch_mcp_call(auth, {"tool": "modot_write_memory", "arguments": {"title": "联调结论", "body": "记住这个配置", "scope": "project"}}, self.sv)
        self.assertTrue(mem_res.get("ok"), msg=str(mem_res))
        plug_res = CE.dispatch_mcp_call(auth, {"tool": "modot_inspect_plugin_tools", "arguments": {}}, self.sv)
        self.assertTrue(plug_res.get("ok"), msg=str(plug_res))
        self.assertIn("plugins", plug_res)
        eng_res = CE.dispatch_mcp_call(auth, {"tool": "modot_list_engines", "arguments": {}}, self.sv)
        self.assertTrue(eng_res.get("ok"))
        self.assertNotIn("externalMcp", eng_res)

    def test_v115_agy_regression_fixes_context_artifacts_mcp_and_approval(self):
        from loop import artifacts as ART
        from loop import cli_engines as CE
        from loop import permissions as PERM
        from loop import workbench as W

        # 1. AGY 多步 step_update 单次上下文占用 vs 末尾累计账单 result.usage：
        #    promptTokens 必须取最后一步单次占用（15,280），绝不把累计账单（2,160,000）当上下文占用！
        fake_agy_py = self.tmp / "fake_agy_multistep.py"
        fake_agy_py.write_text(
            "import json\n"
            "print(json.dumps({'event':'init','conversation_id':'agy_conv_1'}), flush=True)\n"
            "print(json.dumps({'event':'step_update','step_update':{'step_index':1,'state':'DONE','step_type':'agent_response',"
            "'usage':{'input_tokens':15122,'output_tokens':101,'thinking_tokens':61,'cache_read_tokens':0}}}), flush=True)\n"
            "print(json.dumps({'event':'step_update','step_update':{'step_index':3,'state':'DONE','step_type':'agent_response',"
            "'text_delta':'已完成','usage':{'input_tokens':2354,'output_tokens':10,'thinking_tokens':8,'cache_read_tokens':12926}}}), flush=True)\n"
            "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'已完成',"
            "'usage':{'input_tokens':17476,'output_tokens':111,'thinking_tokens':69,'cache_read_tokens':12926}}}), flush=True)\n",
            encoding="utf-8",
        )
        fake_agy_cmd = self.tmp / "fake_agy_multistep.cmd"
        fake_agy_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{fake_agy_py}"\r\n', encoding="utf-8")
        cfg = CE.load_config()
        cfg["engines"]["agy"]["executablePath"] = str(fake_agy_cmd)
        CE.save_config(cfg)

        live_usages = []
        res = CE.run_cli_turn(
            engine_id="agy",
            prompt="测试分步上下文",
            cwd=str(self.tmp),
            conversation_id="c_agy_step_ctx",
            run_id="r_agy_step_ctx",
            model="gemini-4-neon-high",
            on_ir=lambda ev: live_usages.append(ev) if ev.get("type") == "usage" else None,
        )
        self.assertTrue(res["ok"], msg=str(res))
        u = res["usage"]
        # 最后一步真实上下文 = 2354 + 12926 = 15280，而不是累计 17476 + 12926 = 30402
        self.assertEqual(u["promptTokens"], 15280)
        self.assertEqual(u["cachedTokens"], 12926)
        self.assertEqual(u["billingPromptTokens"], 30402)
        # output/reasoning 不重复叠加 step + result
        self.assertEqual(u["outputTokens"], 111)
        self.assertEqual(u["reasoningTokens"], 69)
        # on_ir 仅收到 2 次分步 usage，不重复推送累计 result usage
        self.assertEqual(len(live_usages), 2)

        # 2. 创建普通会话并验证 HTML/SVG/JSON 产物原样保留 MIME 与扩展名
        _, conv = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "回归全量验证"}, self.sv)
        cid = conv["id"]
        run_dir = self.sv._resolve_sid(cid)
        W.RT.register(run_dir, os.getpid(), policy="workspace")
        rt_rid = W.RT.read(run_dir)["run_id"]
        auth = {"conversationId": cid, "runId": rt_rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}

        html_res = CE.dispatch_mcp_call(auth, {
            "tool": "modot_publish_artifact",
            "arguments": {
                "title": "HTML 预览卡",
                "content": "<div><h1>OK</h1><style>h1{color:green}</style></div>",
                "mime_type": "text/html",
                "filename": "demo.html",
            },
        }, self.sv)
        self.assertTrue(html_res.get("ok"), msg=str(html_res))
        art_ver = html_res["version"]
        self.assertEqual(art_ver["mime"], "text/html")
        self.assertEqual(art_ver["extension"], ".html")
        read_back = ART.read_version(cid, html_res["id"], art_ver["id"])
        self.assertIn("<h1>OK</h1>", read_back["text"])

        svg_res = CE.dispatch_mcp_call(auth, {
            "tool": "modot_publish_artifact",
            "arguments": {
                "title": "SVG 图表",
                "content": "<svg xmlns='http://www.w3.org/2000/svg' width='20' height='20'></svg>",
                "mime_type": "image/svg+xml",
            },
        }, self.sv)
        self.assertTrue(svg_res.get("ok"), msg=str(svg_res))
        self.assertEqual(svg_res["version"]["mime"], "image/svg+xml")

        # 3. modot_read_conversation 允许普通会话读取自身摘要
        self_read = CE.dispatch_mcp_call(auth, {
            "tool": "modot_read_conversation",
            "arguments": {"conversation_id": cid},
        }, self.sv)
        self.assertTrue(self_read.get("ok"), msg=str(self_read))

        # 4. 父会话写 session 记忆 -> 子会话只读继承 -> 父会话可 modot_delete_memory 停用
        w_mem = CE.dispatch_mcp_call(auth, {
            "tool": "modot_write_memory",
            "arguments": {"title": "父会话约定", "body": "接口字段使用 camelCase", "scope": "session"},
        }, self.sv)
        self.assertTrue(w_mem.get("ok"), msg=str(w_mem))
        nid = w_mem["id"]

        _, child_conv = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "子任务验证记忆继承"}, self.sv)
        child_id = child_conv["id"]
        child_dir = self.sv._resolve_sid(child_id)
        W.RT.register(child_dir, os.getpid(), policy="workspace")
        child_rid = W.RT.read(child_dir)["run_id"]
        W.change_registry(lambda reg: reg["threads"][child_id].__setitem__("handoffFrom", {"conversationId": cid, "title": "父会话"}))
        child_auth = {"conversationId": child_id, "runId": child_rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}
        c_mem = CE.dispatch_mcp_call(child_auth, {"tool": "modot_read_memory", "arguments": {"query": "camelCase"}}, self.sv)
        self.assertTrue(c_mem.get("ok"), msg=str(c_mem))
        self.assertEqual(c_mem["count"], 1)
        self.assertTrue(c_mem["nodes"][0].get("inheritedFromParent"))

        d_mem = CE.dispatch_mcp_call(auth, {"tool": "modot_delete_memory", "arguments": {"node_id": nid}}, self.sv)
        self.assertTrue(d_mem.get("ok"), msg=str(d_mem))
        after_del = CE.dispatch_mcp_call(auth, {"tool": "modot_read_memory", "arguments": {"query": "camelCase"}}, self.sv)
        self.assertEqual(after_del["count"], 0)

        # 5. modot_start_application 在非 Git 普通目录返回清晰可操作指引（不再 400 revision_conflict）
        work_dir = self.tmp / "plain_conv_folder"
        work_dir.mkdir(parents=True)
        work_res = {"id": "wr_plain", "kind": "code", "name": "会话目录", "path": str(work_dir), "permission": "read", "write": True, "execute": True}
        def _bind_plain(reg):
            th = reg["threads"][cid]
            th["workResource"] = work_res
            th["resourceIds"] = [work_res["id"]]
            th["resourceSnapshot"] = {"resources": [dict(work_res)]}
        W.change_registry(_bind_plain)
        app_res = CE.dispatch_mcp_call(auth, {
            "tool": "modot_start_application",
            "arguments": {"argv": ["python", "-m", "http.server", "8080"]},
        }, self.sv)
        self.assertFalse(app_res.get("ok"))
        self.assertEqual(app_res.get("code"), "git_repository_required")

        # 6. modot_create_scheduled_task 在完全访问权限（full）下也必须真实弹出人工审卡（human_only=True），拒绝则绝不落地
        PERM.save_new_chat_profile(cid, {"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": False, "revision": 1})
        result_holder: dict = {}

        def _invoke_create():
            result_holder["res"] = CE.dispatch_mcp_call(auth, {
                "tool": "modot_create_scheduled_task",
                "arguments": {
                    "title": "验证 full 档强制人工审卡",
                    "instructions": "仅测试用",
                    "frequency": "once",
                    "date": "2026-12-31",
                    "time": "23:59",
                    "enabled": False,
                },
            }, self.sv)

        th = threading.Thread(target=_invoke_create, daemon=True)
        th.start()
        pending_req = None
        for _ in range(50):
            reqs = PERM.listing(summary=False, session=cid)
            pending_req = next((r for r in reqs if r.get("state") == "pending" and (r.get("action") or {}).get("kind") == "scheduled-task-create"), None)
            if pending_req:
                break
            time.sleep(0.05)
        self.assertIsNotNone(pending_req, "full 档下 modot_create_scheduled_task 必须挂起在 pending 人工审卡")
        # 模拟用户在界面点击拒绝
        PERM.route("POST", [pending_req["id"]], {"decision": "deny", "fingerprint": pending_req["fingerprint"], "note": "测试拒绝"})
        th.join(timeout=5)
        self.assertFalse(th.is_alive())
        self.assertFalse(result_holder["res"].get("ok"))
        self.assertEqual(result_holder["res"].get("code"), "approval_denied")

        # 7. modot_atlas_record_turn 拒绝非 Git 目录，绑定 Git 后接受字符串数组 flows / risks 并成功写入 Atlas
        (work_dir / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
        atlas_payload = {
            "tool": "modot_atlas_record_turn",
            "arguments": {
                "title": "验证字符串数组 flows/risks 兼容",
                "summary": "补齐 MCP 字符串简写到 Atlas 结构化对象的自动映射",
                "kind": "fix",
                "before_after": "传入字符串数组报错 -> 自动映射为合法结构化对象",
                "flows": ["入口 -> hello() -> 返回 ok"],
                "risks": ["空目录时需优雅降级写入 summary"],
            },
        }
        atlas_non_git = CE.dispatch_mcp_call(auth, atlas_payload, self.sv)
        self.assertFalse(atlas_non_git.get("ok"))
        self.assertEqual(atlas_non_git.get("code"), "not_git_repo")
        W.git(W.register(str(work_dir)), ["init"])
        try:
            atlas_res = CE.dispatch_mcp_call(auth, atlas_payload, self.sv)
            self.assertTrue(atlas_res.get("ok"), msg=str(atlas_res))
            self.assertTrue((atlas_res.get("turn") or {}).get("turnId"))
        finally:
            shutil.rmtree(work_dir / ".git", ignore_errors=True)

        # 8. 重启 Modot 后 CLI 会话（含旧 session.json 缺少 taskInput 及项目会话）可自动续跑与手动点击续跑
        from loop import conversation_recovery as CRV
        class _FakeSrvForRecovery:
            PENDING_CLAIMED = "pending.claimed"
            PENDING_RESULT = "pending.result"
        legacy_cli_ckpt = {
            "run_id": rt_rid,
            "status": "running",
            "task": "继续排查",
            "msgs": [{"role": "user", "content": "继续排查"}],
            "engineBinding": {"kind": "cli", "engine": "agy", "model": "gemini-4-neon-high", "externalSessionId": "ext_1"},
        }
        self.assertTrue(CRV.eligible(run_dir, rt_rid, legacy_cli_ckpt, _FakeSrvForRecovery(), allow_paused=False))
        self.assertTrue(CRV.eligible(run_dir, rt_rid, dict(legacy_cli_ckpt, status="paused"), _FakeSrvForRecovery(), allow_paused=True))
        # 项目会话（projectless=False）手动点续跑（allow_paused=True）也应放行
        W.change_registry(lambda reg: reg["threads"][cid].__setitem__("projectless", False))
        self.assertTrue(CRV.eligible(run_dir, rt_rid, dict(legacy_cli_ckpt, status="paused"), _FakeSrvForRecovery(), allow_paused=True))
        W.change_registry(lambda reg: reg["threads"][cid].__setitem__("projectless", True))

        # 9. P0：modot_open_workroom_file 拦截工作目录外的绝对系统路径
        outside_abs = CE.dispatch_mcp_call(auth, {
            "tool": "modot_open_workroom_file",
            "arguments": {"path": r"C:\Windows\System32\drivers\etc\hosts"},
        }, self.sv)
        self.assertFalse(outside_abs.get("ok"))
        self.assertEqual(outside_abs.get("code"), "invalid_file_link")
        self.assertEqual(outside_abs.get("httpStatus"), 403)

        # 10. P1：modot_read_conversation 支持 generation + position + offset 续读截断长回复
        from loop.session import Session
        s_obj = Session(run_dir)
        s_obj.emit("user", text="请输出超长文本", run_id=rt_rid)
        s_obj.emit("say", role="executor", turn=1, text="A" * 1200 + "TAIL_MARKER_OK", run_id=rt_rid)
        page1 = CE.dispatch_mcp_call(auth, {
            "tool": "modot_read_conversation",
            "arguments": {"conversation_id": cid},
        }, self.sv)
        self.assertTrue(page1.get("ok"), msg=str(page1))
        long_turn = next(t for t in page1["turns"] if t["role"] == "assistant")
        self.assertEqual(long_turn.get("nextOffset"), 1000)
        page2 = CE.dispatch_mcp_call(auth, {
            "tool": "modot_read_conversation",
            "arguments": {
                "conversation_id": cid,
                "generation": page1["generation"],
                "position": long_turn["position"],
                "offset": long_turn["nextOffset"],
            },
        }, self.sv)
        self.assertTrue(page2.get("ok"), msg=str(page2))
        self.assertIn("TAIL_MARKER_OK", page2["turns"][0]["text"])

        # 11. P2：更新已 retired 记忆节点自动重新激活为 active；CSV 产物保留 text/csv；非 Git code 子任务返回清晰指引
        re_mem = CE.dispatch_mcp_call(auth, {
            "tool": "modot_write_memory",
            "arguments": {"node_id": nid, "title": "父会话约定-复活", "body": "重新激活后可读", "scope": "session"},
        }, self.sv)
        self.assertTrue(re_mem.get("ok"), msg=str(re_mem))
        self.assertTrue(re_mem.get("reactivated"))
        after_revive = CE.dispatch_mcp_call(auth, {"tool": "modot_read_memory", "arguments": {"query": "重新激活后可读"}}, self.sv)
        self.assertEqual(after_revive["count"], 1)

        csv_res = CE.dispatch_mcp_call(auth, {
            "tool": "modot_publish_artifact",
            "arguments": {"title": "成绩表", "content": "name,score\nA,99\n", "mime_type": "text/csv", "filename": "scores.csv"},
        }, self.sv)
        self.assertTrue(csv_res.get("ok"), msg=str(csv_res))
        self.assertEqual(csv_res["version"]["mime"], "text/csv")
        self.assertEqual(csv_res["version"]["extension"], ".csv")

        sub_code = CE.dispatch_mcp_call(auth, {
            "tool": "modot_create_subtask",
            "arguments": {"title": "代码子任务测试", "goal": "改文件", "kind": "code"},
        }, self.sv)
        self.assertFalse(sub_code.get("ok"))
        self.assertEqual(sub_code.get("code"), "git_repository_required")

        # 12. P2：modot_list_conversations 过滤虚拟项目 kind="subtask"；WorkBuddy 解析 stream_event thinking_delta
        W.change_registry(lambda reg: reg.setdefault("projects", {}).__setitem__("sub_proj_1", {"id": "sub_proj_1", "name": "隔离子任务", "kind": "subtask"}))
        listed = CE.dispatch_mcp_call(auth, {"tool": "modot_list_conversations", "arguments": {"scope": "all"}}, self.sv)
        self.assertTrue(listed.get("ok"))
        self.assertFalse(any(p.get("name") == "隔离子任务" for p in (listed.get("projects") or [])))

        wb = CE.WorkBuddyAdapter()
        wb_th = wb.parse_line(json.dumps({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "先拆解需求"}},
        }))
        self.assertEqual(wb_th, [{"type": "thought", "text": "先拆解需求", "delta": True}])
        wb_txt = wb.parse_line(json.dumps({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "结论如下"}},
        }))
        self.assertEqual(len(wb_txt), 1)
        self.assertEqual(wb_txt[0]["type"], "message")
        self.assertEqual(wb_txt[0]["text"], "结论如下")
        self.assertTrue(wb_txt[0]["delta"])
        self.assertEqual(wb_txt[0]["mode"], "delta")
        self.assertFalse(wb_txt[0]["completed"])

    def test_round9_cli_ask_mode_worktree_diff_permission_inheritance_and_desktop(self):
        from loop import cli_engines as CE
        from loop import desktop_tools as DT
        from loop import permissions
        from loop import projects
        from loop import shared_conversations as SC
        from loop import subtasks
        from loop import workbench as W
        from loop.session import Session

        # 1. collect_worktree_diff 统计未追踪新增文本文件行数（修复侧栏 +0 -0 与正文 +2 -0 不一致）
        repo = self.tmp / "mreader_repo"
        repo.mkdir()
        git = _git_exe()
        subprocess.run([git, "init"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.email", "t@example.com"], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
        (repo / "README.md").write_text("# Mreader\n", encoding="utf-8")
        subprocess.run([git, "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)
        (repo / "modot_git_diff_probe.txt").write_text("line1\nline2\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
            gd = CE.collect_worktree_diff(repo)
        self.assertTrue(gd["available"])
        self.assertEqual(gd["filesChanged"], 1)
        self.assertEqual(gd["added"], 2)
        self.assertEqual(gd["removed"], 0)
        self.assertEqual(gd["files"][0]["added"], 2)

        # 2. 外部 CLI ask 模式自动放行 Modot Local MCP + ensure_subprocess_env 注入 HARNESS_GIT 目录
        with mock.patch.dict(os.environ, {"HARNESS_GIT": git, "PATH": str(self.tmp)}):
            sub_env = CE.ensure_subprocess_env(sys.executable)
        self.assertIn(str(Path(git).resolve().parent).lower(), sub_env["PATH"].lower())

        cx_cmd, _ = CE.CodexAdapter().build_command(
            "codex.exe", prompt="hi", cwd=str(repo), permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "bridge.py"],
        )
        self.assertIn('mcp_servers.modot.default_tools_approval_mode="approve"', cx_cmd)

        agy_temps: list[Path] = []
        agy_cleanups = []
        agy_cmd, _ = CE.AgyAdapter().build_command(
            "agy.exe", prompt="hi", cwd=str(repo), permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "bridge.py"], temp_files=agy_temps, cleanup_hooks=agy_cleanups,
        )
        try:
            self.assertIn("--settings", agy_cmd)
            sf_path = Path(agy_cmd[agy_cmd.index("--settings") + 1])
            sf_data = json.loads(sf_path.read_text(encoding="utf-8"))
            self.assertIn("mcp(modot/*)", sf_data["permissions"]["allow"])
        finally:
            for h in agy_cleanups:
                h()
            for tf in agy_temps:
                tf.unlink(missing_ok=True)

        wb_temps: list[Path] = []
        wb_cmd, _ = CE.WorkBuddyAdapter().build_command(
            "codebuddy.cmd", prompt="hi", cwd=str(repo), permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "bridge.py"], temp_files=wb_temps,
        )
        try:
            self.assertIn("--allowedTools", wb_cmd)
            self.assertIn("mcp__modot__*", wb_cmd)
        finally:
            for tf in wb_temps:
                tf.unlink(missing_ok=True)

        # 3. AGY ERROR 步骤状态映射到 failed，denied_actions 产生 error 级 attention（不再伪装 running/success）
        agy = CE.AgyAdapter()
        err_evs = agy.parse_line(json.dumps({
            "event": "step_update",
            "step_update": {
                "step_index": 4, "state": "ERROR", "step_type": "tool", "tool_name": "call_mcp_tool",
                "tool_info": {"name": "call_mcp_tool", "error": {"type": "TOOL_ERROR", "message": "denied"}},
            },
        }))
        self.assertEqual(len(err_evs), 1)
        self.assertEqual(err_evs[0]["state"], "failed")
        self.assertFalse(err_evs[0]["ok"])

        den_evs = agy.parse_line(json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "response": "", "denied_actions": [{"action": "mcp", "display_name": "McpTool"}]},
        }))
        att = [e for e in den_evs if e["type"] == "attention"]
        self.assertTrue(att)
        self.assertEqual(att[0]["level"], "error")
        self.assertIn("McpTool", att[0]["text"])

        # 4. 真实 Git 项目：worktree=True 在 assign 时预建独立 Worktree 分支；跨项目继承父权限默认关、开启后生效；code 子任务通过校验
        proj = projects.open_folder(str(repo), confirm=True)
        pid = proj["id"]
        # 创建一个无项目父会话并设为 full 权限
        code_par, parent = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "总控父会话", "workFolder": True}, self.sv)
        self.assertEqual(code_par, 200)
        parent_id = parent["id"]
        permissions.save_new_chat_profile(parent_id, {"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": True, "revision": 1})

        # 4a. 默认 inheritParentPermission=False：跨项目派生子会话回落默认 ask，同时预建独立 Git worktree 分支（非 main）
        self.assertFalse(permissions.inherit_parent_permission())
        with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
            with mock.patch.object(permissions, "authorize", return_value="g_wt"):
                child_ask = SC.assign(
                    parent_id,
                    {"title": "Mreader默认权限子会话", "task": "核对代码", "project_id": pid, "worktree": True, "start": False},
                    self.sv,
                    lambda: None,
                )
        self.assertTrue(child_ask["ok"], msg=str(child_ask))
        self.assertEqual(permissions.profile(child_ask["conversationId"])["mode"], "ask")
        self.assertIsNotNone(child_ask.get("worktree"), msg=str(child_ask))
        self.assertTrue(child_ask["worktree"]["branch"].startswith("agent/chat-"))
        self.assertTrue(Path(child_ask["worktree"]["path"]).is_dir())

        # 4b. 开启 inheritParentPermission=True：跨项目派生子会话直接继承父会话 full + sandboxDraft=True
        cur_def = permissions.default_profile()
        upd_def = permissions.change_preset({"inheritParentPermission": True, "expectedRevision": cur_def["revision"]})
        self.assertTrue(upd_def["inheritParentPermission"])
        self.assertTrue(permissions.inherit_parent_permission())
        with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
            with mock.patch.object(permissions, "authorize", return_value="g_inh"):
                child_full = SC.assign(
                    parent_id,
                    {"title": "Mreader继承全权子会话", "task": "改码测试", "project_id": pid, "worktree": True, "start": False},
                    self.sv,
                    lambda: None,
                )
        self.assertTrue(child_full["ok"], msg=str(child_full))
        self.assertTrue(child_full.get("inheritedPermission"))
        c_prof = permissions.profile(child_full["conversationId"])
        self.assertEqual(c_prof["mode"], "full")
        self.assertTrue(c_prof["sandboxDraft"])

        # 4c. 项目子会话在 ask 档（scope 靠 checkoutAccess 授权写权）调用 subtasks.create(kind="code") 不再报 resource_denied
        ask_cid = child_ask["conversationId"]
        projects.snapshot(ask_cid)
        ask_scope = projects.scope(ask_cid)
        ask_code_res = next(r for r in ask_scope["resources"] if r["kind"] == "code")
        run_d = self.runs_dir / ask_cid
        run_d.mkdir(parents=True, exist_ok=True)
        W.RT.register(run_d, os.getpid(), policy="workspace")
        sub_rid = W.RT.read(run_d)["run_id"]
        from loop import tools as T
        tok_sub = T.set_call({"sessionId": ask_cid, "runId": sub_rid, "actionId": "act_sub_1", "tool": "create_subtask", "mcpOrigin": "cli_engine"})
        try:
            with mock.patch.object(subtasks, "_schedule_locked", return_value=None), \
                 mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
                sub_res = subtasks.create(
                    ask_cid,
                    {
                        "goal": "检查 Mreader 入口文件",
                        "kind": "code",
                        "request_key": "req_mreader_code_1",
                        "resource_ids": [ask_code_res["id"]],
                        "expected_revision": ask_scope["revision"],
                    },
                    self.sv,
                )
            self.assertTrue(sub_res.get("id"))
            self.assertEqual(sub_res.get("kind"), "code")
            self.assertTrue(sub_res["resources"][0]["write"])
        finally:
            T.reset_call(tok_sub)

        # 5. _latest_public_preview 仅提取助手回复，绝不回显 user prompt
        prev_dir = self.runs_dir / "preview_only_user"
        prev_dir.mkdir(parents=True, exist_ok=True)
        ps = Session(prev_dir)
        ps.emit("user", text="用户发出的指令不应被当作回复预览", run_id="r_p1")
        self.assertIsNone(SC._latest_public_preview(prev_dir))
        ps.emit("say", role="executor", turn=1, text="这是子会话真实的助手结论", run_id="r_p1")
        self.assertIn("真实的助手结论", SC._latest_public_preview(prev_dir) or "")

        # 6. desktop_tools P2：空查询邮箱脱敏 + dialog_closed 支持内置浏览器 openDialogCount==0 + include_browser_tabs=False 区分状态
        trimmed, was_trimmed = DT._trim_empty_query_targets([
            {"targetId": "win:1", "backend": "host_desktop", "state": "visible_background", "title": "收件箱 - alice.smith@example.com - Mail", "appName": "Mail"},
        ], query="")
        self.assertTrue(was_trimmed)
        self.assertNotIn("alice.smith@example.com", trimmed[0]["title"])
        self.assertIn("[邮箱已脱敏]", trimmed[0]["title"])
        self.assertTrue(trimmed[0].get("emailRedacted"))

        class _FakeTabBackend:
            name = "builtin_browser_cdp"
            isolated_input = True
            def available(self): return True
            def observe(self, target_id, **kw): return {"ok": True, "openDialogCount": 0, "controls": []}
            def list_targets_with_status(self, **kw): return [], {"status": "empty"}

        with mock.patch("loop.desktop_backend.resolve_backend", return_value=_FakeTabBackend()):
            done_dlg, res_dlg = DT._check_wait_condition({"id": "op_1", "until": "dialog_closed", "targetId": "tab:t1"})
        self.assertTrue(done_dlg)
        self.assertTrue(res_dlg["ok"])
        self.assertEqual(res_dlg["observedFacts"]["openDialogCount"], 0)

        from loop.tools import Registry
        reg_dt = Registry()
        dt_sess = Session(self.runs_dir / "dt_probe")
        DT.install(dt_sess, self.tmp, reg_dt)
        with mock.patch("loop.desktop_backend.all_backends", return_value=[_FakeTabBackend()]), \
             mock.patch.object(permissions, "authorize", return_value="g_dt"):
            list_res = reg_dt._tools["desktop_list_targets"].fn(query="", include_browser_tabs=False)
        self.assertTrue(list_res["ok"])
        self.assertEqual(list_res["builtinBrowserStatus"], "available_skipped")
        self.assertTrue(list_res["canOpenBuiltinPage"])

    def test_round10_autonomous_orchestration_role_routing_and_worktree_fixes(self):
        from loop import cli_engines as CE
        from loop import code_service
        from loop import permissions
        from loop import projects
        from loop import shared_conversations as SC
        from loop import tools as T
        from loop import workbench as W

        git = _git_exe()

        # 1. 权限开关：allowAutonomousCrossProject 与 allowAgentCreateProject 默认关闭，支持持久化切换
        self.assertFalse(permissions.allow_autonomous_cross_project())
        self.assertFalse(permissions.allow_agent_create_project())
        cur = permissions.default_profile()
        upd = permissions.change_preset({
            "inheritParentPermission": True,
            "allowAutonomousCrossProject": True,
            "allowAgentCreateProject": True,
            "expectedRevision": cur["revision"],
        })
        self.assertTrue(upd["allowAutonomousCrossProject"])
        self.assertTrue(upd["allowAgentCreateProject"])
        self.assertTrue(permissions.allow_autonomous_cross_project())
        self.assertTrue(permissions.allow_agent_create_project())

        # 2. 总控父会话（full 档）自主调用 modot_create_project 在工作总目录新建并 git init 项目（免人工审批弹窗）
        code_par, parent = W.conversation_route(
            "POST", ["conversations", "threads"], {}, {"title": "工作室总控", "workFolder": True}, self.sv,
        )
        self.assertEqual(code_par, 200)
        parent_id = parent["id"]
        permissions.save_new_chat_profile(parent_id, {"mode": "full", "sandboxMode": "danger-full-access", "sandboxDraft": False, "revision": 1})

        p_dir = self.runs_dir / parent_id
        p_dir.mkdir(parents=True, exist_ok=True)
        W.RT.register(p_dir, os.getpid(), policy="full")
        p_rid = W.RT.read(p_dir)["run_id"]
        p_auth = {"conversationId": parent_id, "runId": p_rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}

        with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
            proj_res = CE.dispatch_mcp_call(p_auth, {
                "tool": "modot_create_project",
                "arguments": {"name": "MiniGameStudio", "description": "多员工协作小游戏项目", "init_git": True},
            }, self.sv)
        self.assertTrue(proj_res.get("ok"), msg=str(proj_res))
        self.assertTrue(proj_res.get("gitInitialized"))
        self.assertTrue(proj_res.get("autonomousApproved"))
        new_pid = proj_res["projectId"]
        new_proj_path = Path(proj_res["path"])
        self.assertTrue((new_proj_path / ".git").is_dir())
        # 放入 package.json 并提交，供后续 Worktree + test_workroom 探测 ["node"]
        (new_proj_path / "package.json").write_text('{"name":"minigame","version":"1.0.0"}\n', encoding="utf-8")
        subprocess.run([git, "add", "package.json"], cwd=new_proj_path, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "add package.json"], cwd=new_proj_path, check=True, capture_output=True)

        # 3. 自主跨项目派单（免弹窗 + 自动继承 full 权限 + 预建独立 Worktree）
        with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
            fork_res = CE.dispatch_mcp_call(p_auth, {
                "tool": "modot_fork_conversation",
                "arguments": {
                    "title": "员工1 · 游戏脚本",
                    "task": "编写核心循环",
                    "project_id": new_pid,
                    "worktree": True,
                    "start": False,
                },
            }, self.sv)
        self.assertTrue(fork_res.get("ok"), msg=str(fork_res))
        child_id = fork_res["conversationId"]
        self.assertEqual(permissions.profile(child_id)["mode"], "full")
        wt = fork_res.get("worktree") or {}
        wt_path = Path(wt.get("path") or "")
        self.assertTrue(wt_path.is_dir())
        self.assertTrue((wt_path / ".git").is_file())

        # 3b. 受监督子会话不可自主建项目（防递归 max_depth=1）
        c_dir = self.runs_dir / child_id
        c_dir.mkdir(parents=True, exist_ok=True)
        W.RT.register(c_dir, os.getpid(), policy="full")
        c_rid = W.RT.read(c_dir)["run_id"]
        c_auth = {"conversationId": child_id, "runId": c_rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}
        rec_block = CE.dispatch_mcp_call(c_auth, {"tool": "modot_create_project", "arguments": {"name": "IllegalSubProj"}}, self.sv)
        self.assertFalse(rec_block.get("ok"))
        self.assertEqual(rec_block.get("code"), "recursion_blocked")

        # 4. Round 10 P1：外部 CLI（mcpOrigin="cli_engine"）在新建 Worktree 下通过 code_service.context_resource(..., "execute")
        projects.snapshot(child_id)
        c_scope = projects.scope(child_id)
        c_code = next(r for r in c_scope["resources"] if r["kind"] == "code")
        c_ws_root = W.workspace(W.registry()["threads"][child_id]["workspaceId"])["path"]
        tok_exec = T.set_call({"sessionId": child_id, "runId": c_rid, "actionId": "act_pv_1", "tool": "modot_start_application", "mcpOrigin": "cli_engine"})
        try:
            _, res_exec, _, _ = code_service.context_resource(c_ws_root, c_code["id"], "execute")
            self.assertTrue(res_exec.get("execute"))
        finally:
            T.reset_call(tok_exec)

        # 5. Round 10 P2：外部 MCP modot_test_workroom(operation="list") 在 Worktree 下正确探测到 ["node"]
        tw_res = CE.dispatch_mcp_call(c_auth, {"tool": "modot_test_workroom", "arguments": {"operation": "list"}}, self.sv)
        self.assertTrue(tw_res.get("ok"), msg=str(tw_res))
        self.assertIn("node", tw_res.get("detectedStacks") or [])

        # 6. Round 10 Env Obs #1：AGY 在 Git Worktree 目录下自动添加 --add-dir <主仓库 .git>
        agy_temps: list[Path] = []
        agy_cleanups = []
        agy_cmd, _ = CE.AgyAdapter().build_command(
            "agy.exe", prompt="git branch", cwd=str(wt_path), permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "bridge.py"], temp_files=agy_temps, cleanup_hooks=agy_cleanups,
        )
        try:
            self.assertIn("--add-dir", agy_cmd)
            added_dir = Path(agy_cmd[agy_cmd.index("--add-dir") + 1]).resolve()
            self.assertEqual(added_dir, (new_proj_path / ".git").resolve())
        finally:
            for h in agy_cleanups:
                h()
            for tf in agy_temps:
                tf.unlink(missing_ok=True)

        # 7. 团队分工与成本档位配置：保存 -> modot_list_engines 与总控前置提示同步生效
        code_cfg, cfg_res = CE.route(
            "POST", ["config"], {},
            {
                "engines": {
                    "agy": {"roleNote": "总控架构、复杂排查与美术统筹", "costTier": "high"},
                    "codex": {"roleNote": "后端逻辑与自动化单测", "costTier": "medium"},
                },
                "apiRoles": {
                    "deepseek_mock": {"roleNote": "便宜快速，适合文档整理与低级杂活", "costTier": "low"},
                },
            },
            self.sv,
        )
        self.assertEqual(code_cfg, 200)
        self.assertTrue(cfg_res.get("dispatchPolicy", {}).get("allowAutonomousCrossProject"))
        eng_list = CE.dispatch_mcp_call(p_auth, {"tool": "modot_list_engines", "arguments": {}}, self.sv)
        self.assertTrue(eng_list.get("ok"))
        agy_row = next(e for e in eng_list["engines"] if e["id"] == "agy")
        self.assertEqual(agy_row["costTier"], "high")
        self.assertIn("美术统筹", agy_row["roleNote"])
        self.assertTrue(eng_list["dispatchPolicy"]["allowAgentCreateProject"])

        preamble = CE.build_runtime_context_preamble("agy", parent_id, is_supervised_child=False)
        self.assertIn("用户设定的团队分工与成本参考", preamble)
        self.assertIn("美术统筹", preamble)
        self.assertIn("高成本主力", preamble)

    def test_cli_activity_idle_timeout_vs_active_streaming(self):
        """活跃流式输出超过单次空闲窗口时不误杀；真正静默超空闲窗口时安全终止并标明 idle。"""
        from loop import cli_engines as CE

        t_scale = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))
        idle_ok_t = round(2.5 * t_scale, 2)
        chunk_gap_t = round(0.9 * t_scale, 2)
        idle_tmo_t = round(1.5 * t_scale, 2)

        # 1. 每 0.9s 活跃输出一次、总时长 ~3.6s > idle_ok_t=2.5s，应成功完成而不被空闲超时误杀
        active_py = self.tmp / "fake_agy_active_stream.py"
        active_py.write_text(
            "import json, time\n"
            "print(json.dumps({'event':'init','conversation_id':'agy_act_1'}), flush=True)\n"
            "for i in range(4):\n"
            f"    time.sleep({chunk_gap_t})\n"
            "    print(json.dumps({'event':'step_update','step_update':{'step_index':i+1,'state':'DONE','step_type':'agent_response','text_delta':f'part{i} '}}), flush=True)\n"
            "print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'all done'}}), flush=True)\n",
            encoding="utf-8",
        )
        active_cmd = self.tmp / "fake_agy_active_stream.cmd"
        active_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{active_py}"\r\n', encoding="utf-8")
        cfg = CE.load_config()
        cfg["engines"]["agy"]["executablePath"] = str(active_cmd)
        CE.save_config(cfg)

        res_ok = CE.run_cli_turn(
            engine_id="agy",
            prompt="active stream test",
            cwd=str(self.tmp),
            conversation_id="c_idle_ok",
            run_id="r_idle_ok",
            timeout_sec=idle_ok_t,
            max_wall_sec=round(20.0 * t_scale, 2),
        )
        self.assertTrue(res_ok.get("ok"), msg=str(res_ok))
        self.assertIn("all done", res_ok.get("text") or "")

        # 2. 静默挂起超过 idle timeout_sec 时，应安全终止并返回 code=timeout + timeoutKind=idle
        hung_py = self.tmp / "fake_agy_hung.py"
        hung_py.write_text(
            "import json, time\n"
            "print(json.dumps({'event':'init','conversation_id':'agy_hung_1'}), flush=True)\n"
            f"time.sleep({round(12.0 * t_scale, 2)})\n",
            encoding="utf-8",
        )
        hung_cmd = self.tmp / "fake_agy_hung.cmd"
        hung_cmd.write_text(f'@echo off\r\n"{sys.executable}" "{hung_py}"\r\n', encoding="utf-8")
        cfg["engines"]["agy"]["executablePath"] = str(hung_cmd)
        CE.save_config(cfg)

        res_tmo = CE.run_cli_turn(
            engine_id="agy",
            prompt="hung test",
            cwd=str(self.tmp),
            conversation_id="c_idle_tmo",
            run_id="r_idle_tmo",
            timeout_sec=idle_tmo_t,
            max_wall_sec=round(20.0 * t_scale, 2),
        )
        self.assertFalse(res_tmo.get("ok"))
        self.assertEqual(res_tmo.get("code"), "timeout")
        self.assertEqual(res_tmo.get("timeoutKind"), "idle")
        self.assertIn("无输出活动", res_tmo.get("error") or "")

    def test_round11_owned_attachment_cli_mcp_unwrap_and_shared_workroom(self):
        """验证本会话附件放行/其他 runs 严拦、AGY MCP 拆包与 --add-dir、测试工坊同项目与父子共享、自适应语言提示。"""
        from loop import cli_engines as CE
        from loop import project_workroom as PW
        from loop import workbench as W

        # 1. 本会话附件允许在右侧只读打开，而其他 runs 内部文件与他会话附件仍严拦（安全底线不退让）
        _, conv_a = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "附件主会话"}, self.sv)
        _, conv_b = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "他会话"}, self.sv)
        cid_a, cid_b = conv_a["id"], conv_b["id"]
        att_id = "a" * 32
        att_dir = W.home().resolve() / "attachments" / cid_a / att_id
        att_dir.mkdir(parents=True, exist_ok=True)
        att_file = att_dir / "shot.png"
        att_file.write_bytes(b"\x89PNG\r\n\x1a\n")

        def _reg_att(data):
            data["threads"][cid_a].setdefault("attachments", {})[att_id] = {
                "id": att_id,
                "name": "shot.png",
                "file": "shot.png",
                "kind": "attachment",
                "permission": "read",
                "status": "ready",
                "path": str(att_dir),
                "mime": "image/png",
            }
        W.change_registry(_reg_att)

        resolved_own = PW._validate_local_file_path(cid_a, str(att_file))
        self.assertEqual(resolved_own, att_file.resolve())
        with self.assertRaises(W.Problem) as ctx_other:
            PW._validate_local_file_path(cid_b, str(att_file))
        self.assertEqual(ctx_other.exception.code, "resource_denied")
        with self.assertRaises(W.Problem) as ctx_state:
            PW._validate_local_file_path(cid_a, str(Path(self.sv._resolve_sid(cid_a)) / "session.json"))
        self.assertEqual(ctx_state.exception.code, "resource_denied")

        # 2. AGY call_mcp_tool 拆包为真实 modot_* 工具名与中文标题，且支持 extra_read_dirs -> --add-dir
        adapter = CE.AgyAdapter()
        parsed_ev = adapter._parse_json({
            "event": "step_update",
            "step_update": {
                "step_index": 7,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "call_mcp_tool",
                "tool_info": {
                    "parameters": {
                        "ServerName": "modot",
                        "ToolName": "modot_fork_conversation",
                        "Arguments": {"title": "员工A-像素前端", "task": "做前端"},
                    },
                    "output": "{\"ok\": true, \"conversationId\": \"app-1\", \"title\": \"员工A-像素前端\"}",
                },
            },
        })
        self.assertEqual(len(parsed_ev), 1)
        self.assertEqual(parsed_ev[0]["tool"], "modot_fork_conversation")
        self.assertIn("派发子会话：员工A-像素前端", parsed_ev[0]["title"])

        agy_temps: list[Path] = []
        agy_cleanups = []
        agy_argv, _ = adapter.build_command(
            "agy.exe",
            prompt="check image",
            cwd=str(self.tmp),
            permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "bridge.py"],
            temp_files=agy_temps,
            cleanup_hooks=agy_cleanups,
            extra_read_dirs=[str(att_dir.parent)],
        )
        try:
            self.assertIn("--add-dir", agy_argv)
            self.assertIn(str(att_dir.parent.resolve()), agy_argv)
        finally:
            for h in agy_cleanups:
                h()
            for tf in agy_temps:
                tf.unlink(missing_ok=True)

        # 3. 测试工坊同项目会话共享 + 普通总控父会话只读共享，跨项目无关会话仍隔离 404
        from loop import projects as PROJ
        proj_dir = self.tmp / "shared_proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "package.json").write_text('{"name":"demo"}', encoding="utf-8")
        p_info = PROJ.open_folder(str(proj_dir), True)
        pid = p_info["id"]
        _, w1 = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "员工1", "projectId": pid}, self.sv)
        _, w2 = W.conversation_route("POST", ["conversations", "threads"], {}, {"title": "员工2", "projectId": pid}, self.sv)
        w1_id, w2_id = w1["id"], w2["id"]
        W.change_registry(lambda d: d["threads"][w1_id].__setitem__("handoffFrom", {"conversationId": cid_a}))

        def _mk_auth(cid: str):
            rdir = self.sv._resolve_sid(cid)
            W.RT.register(rdir, os.getpid(), policy="workspace")
            rid = W.RT.read(rdir)["run_id"]
            return {"conversationId": cid, "runId": rid, "groups": list(CE.MODOT_MCP.DEFAULT_ENABLED_GROUPS)}

        a_w1, a_w2, a_parent, a_other = _mk_auth(w1_id), _mk_auth(w2_id), _mk_auth(cid_a), _mk_auth(cid_b)
        saved = CE.dispatch_mcp_call(a_w1, {
            "tool": "modot_test_workroom",
            "arguments": {
                "operation": "save",
                "definition": {
                    "name": "shared-qa",
                    "description": "project shared scenario",
                    "runner": "command",
                    "argv": ["node", "-v"],
                },
            },
        }, self.sv)
        self.assertTrue(saved.get("ok"), msg=str(saved))
        sc_id = saved["id"]
        self.assertEqual(saved.get("source"), "project")

        # 同项目兄弟会话可读且列表可见
        w2_list = CE.dispatch_mcp_call(a_w2, {"tool": "modot_test_workroom", "arguments": {"operation": "list"}}, self.sv)
        self.assertTrue(any(s.get("id") == sc_id for s in (w2_list.get("scenarios") or [])))
        w2_read = CE.dispatch_mcp_call(a_w2, {"tool": "modot_test_workroom", "arguments": {"operation": "read", "scenario_id": sc_id}}, self.sv)
        self.assertTrue(w2_read.get("ok"), msg=str(w2_read))

        # 普通总控父会话也可只读列出并读取子会话保存的场景
        p_read = CE.dispatch_mcp_call(a_parent, {"tool": "modot_test_workroom", "arguments": {"operation": "read", "scenario_id": sc_id}}, self.sv)
        self.assertTrue(p_read.get("ok"), msg=str(p_read))

        # 无关会话仍 404 隔离
        o_read = CE.dispatch_mcp_call(a_other, {"tool": "modot_test_workroom", "arguments": {"operation": "read", "scenario_id": sc_id}}, self.sv)
        self.assertFalse(o_read.get("ok"))
        self.assertEqual(o_read.get("code"), "scenario_missing")

        # 4. 前置提示包含可见语言自适应规则
        preamble = CE.build_runtime_context_preamble("agy", cid_a, is_supervised_child=False)
        self.assertIn("可见语言自适应", preamble)


class TestRound12CliHardeningAndAgyWarmPool(unittest.TestCase):
    """第 12 轮：CLI 薄底座加固（防孙进程挂死、三层超时、WorkBuddy 精简、盘符规范化）与 AGY 会话级常驻暖进程池回归。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="modot-r12-warm-"))
        self.work = self.tmp / "ws"
        self.work.mkdir()
        self.cfg_path = self.tmp / "cli_engines.json"
        self._env = mock.patch.dict(os.environ, {"HARNESS_CLI_ENGINES": str(self.cfg_path)})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_py_cli_shim(self, name: str, script_body: str) -> Path:
        py_script = self.tmp / f"{name}.py"
        py_script.write_text(script_body, encoding="utf-8")
        if sys.platform == "win32":
            shim = self.tmp / f"{name}.cmd"
            shim.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_script}" %*\r\n', encoding="utf-8")
            return shim
        shim = self.tmp / f"{name}.sh"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py_script}" "$@"\n', encoding="utf-8")
        shim.chmod(0o755)
        return shim

    def test_workbuddy_strict_mcp_canonical_cwd_preamble_and_persistent_tokens(self):
        from loop import cli_engines as CE

        att = self.tmp / "att_dir"
        att.mkdir()
        temps: list[Path] = []
        argv, _ = CE.WorkBuddyAdapter().build_command(
            "codebuddy.cmd",
            prompt="hello",
            cwd=str(self.work),
            permission_mode="ask",
            mcp_bridge_cmd=[sys.executable, "-m", "loop.modot_mcp_server"],
            temp_files=temps,
            extra_read_dirs=[str(att)],
        )
        try:
            self.assertIn("--strict-mcp-config", argv)
            self.assertIn("--add-dir", argv)
            self.assertIn(str(att.resolve()), argv)
        finally:
            for tf in temps:
                tf.unlink(missing_ok=True)

        if sys.platform == "win32":
            lowered = str(self.work.resolve())
            lowered = lowered[0].lower() + lowered[1:]
            canon = CE._canonical_cwd(lowered)
            self.assertTrue(canon[0].isupper())

        pre = CE.build_runtime_context_preamble("agy", "conv-pre")
        self.assertIn("server restart", pre)

        # 常驻暖令牌不受单轮 conversation_id 吊销影响，支持刷新 runId，且可显式吊销
        cid = f"conv-ptok-{uuid.uuid4().hex[:6]}"
        ephem = CE.issue_run_mcp_token(cid, run_id="r1", permission_mode="ask", persistent=False)
        warm = CE.issue_run_mcp_token(cid, run_id="r1", permission_mode="ask", persistent=True)
        try:
            CE.revoke_run_mcp_token(conversation_id=cid)
            self.assertIsNone(CE.authorize_mcp_token(ephem))
            meta = CE.authorize_mcp_token(warm)
            self.assertIsNotNone(meta)
            self.assertTrue(meta["persistent"])
            self.assertEqual(meta["runId"], "r1")

            self.assertTrue(CE.update_mcp_token_run_id(warm, run_id="r2", permission_mode="full"))
            meta2 = CE.authorize_mcp_token(warm)
            self.assertEqual(meta2["runId"], "r2")
            self.assertEqual(meta2["permissionMode"], "full")

            CE.revoke_run_mcp_token(conversation_id=cid, include_persistent=True)
            self.assertIsNone(CE.authorize_mcp_token(warm))
        finally:
            CE.revoke_mcp_session_token(ephem)
            CE.revoke_mcp_session_token(warm)

    def test_stdout_eof_grandchild_hang_immunity_and_layered_timeouts(self):
        from loop import cli_engines as CE

        # 1. 孙进程继承 stdout 句柄睡 12s，主 CLI 发完 result 立即退出 -> run_cli_turn 应在 4s 内无卡死收口
        pid_file = self.tmp / "grandchild.pid"
        shim_gc = self._make_py_cli_shim(
            "fake_agy_gc",
            f"import json, subprocess, sys\n"
            f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(12)'], close_fds=False)\n"
            f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(p.pid))\n"
            f"print(json.dumps({{'event': 'init', 'conversation_id': 'sid-gc-1'}}), flush=True)\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'conversation_id': 'sid-gc-1', 'status': 'SUCCESS', 'response': 'DONE_WITH_GRANDCHILD'}}}}), flush=True)\n",
        )
        t0 = time.monotonic()
        try:
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_gc), True)):
                res = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="hi",
                    cwd=self.work,
                    conversation_id="c-gc",
                    run_id="r-gc",
                    timeout_sec=10.0,
                    wait_timeout_sec=20.0,
                )
            elapsed = time.monotonic() - t0
            t_scale_gc = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))
            self.assertTrue(res.get("ok"), msg=str(res))
            self.assertEqual(res.get("text"), "DONE_WITH_GRANDCHILD")
            self.assertLess(elapsed, 8.0 * t_scale_gc, msg=f"挂死在孙进程 stdout 上：{elapsed:.2f}s")
            self.assertEqual(res["metrics"]["mode"], "oneshot")
            self.assertFalse(res["metrics"]["warmHit"])
        finally:
            if pid_file.is_file():
                try:
                    gp = int(pid_file.read_text(encoding="utf-8").strip())
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/PID", str(gp)], capture_output=True)
                    else:
                        os.kill(gp, 9)
                except Exception:
                    pass

        # 2. 等待态分级超时：调用 modot_wait_for_conversations 期间超过 idle timeout 不误杀
        t_scale = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))
        idle_t = round(2.5 * t_scale, 2)
        wait_sleep_t = round(3.4 * t_scale, 2)
        shim_wait_ok = self._make_py_cli_shim(
            "fake_agy_wait_ok",
            "import json, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-w-ok'}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'call_mcp_tool', 'tool_info': {'name': 'call_mcp_tool', 'parameters': {'ToolName': 'modot_wait_for_conversations', 'Arguments': {'ids': ['c1']}}}}}), flush=True)\n"
            f"time.sleep({wait_sleep_t})\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'tool', 'tool_name': 'call_mcp_tool', 'tool_info': {'name': 'call_mcp_tool', 'parameters': {'ToolName': 'modot_wait_for_conversations'}}}}), flush=True)\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-w-ok', 'status': 'SUCCESS', 'response': 'WAITED_OK'}}), flush=True)\n",
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_wait_ok), True)):
            res_w = CE.run_cli_turn(
                engine_id="agy",
                prompt="wait child",
                cwd=self.work,
                conversation_id="c-w-ok",
                run_id="r-w-ok",
                timeout_sec=idle_t,
                wait_timeout_sec=round(9.0 * t_scale, 2),
            )
        self.assertTrue(res_w.get("ok"), msg=str(res_w))
        self.assertEqual(res_w.get("text"), "WAITED_OK")
        self.assertEqual(res_w["metrics"]["waitSteps"], 1)

        # 3. 非等待态静默超 idle_limit 触发 timeoutKind="idle"
        shim_idle = self._make_py_cli_shim(
            "fake_agy_idle",
            "import json, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-idle'}), flush=True)\n"
            f"time.sleep({round(9.0 * t_scale, 2)})\n",
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_idle), True)):
            res_i = CE.run_cli_turn(
                engine_id="agy",
                prompt="hang",
                cwd=self.work,
                conversation_id="c-idle",
                run_id="r-idle",
                timeout_sec=idle_t,
                wait_timeout_sec=round(8.0 * t_scale, 2),
            )
        self.assertFalse(res_i.get("ok"))
        self.assertEqual(res_i.get("code"), "timeout")
        self.assertEqual(res_i.get("timeoutKind"), "idle")

        # 4. 等待态超 wait_timeout_sec 触发 timeoutKind="wait"
        shim_wait_to = self._make_py_cli_shim(
            "fake_agy_wait_to",
            "import json, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-w-to'}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 2, 'state': 'ACTIVE', 'step_type': 'tool', 'tool_name': 'call_mcp_tool', 'tool_info': {'name': 'call_mcp_tool', 'parameters': {'ToolName': 'modot_wait_for_conversations'}}}}), flush=True)\n"
            f"time.sleep({round(10.0 * t_scale, 2)})\n",
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_wait_to), True)):
            res_wt = CE.run_cli_turn(
                engine_id="agy",
                prompt="wait too long",
                cwd=self.work,
                conversation_id="c-w-to",
                run_id="r-w-to",
                timeout_sec=idle_t,
                wait_timeout_sec=round(3.6 * t_scale, 2),
            )
        self.assertFalse(res_wt.get("ok"))
        self.assertEqual(res_wt.get("code"), "timeout")
        self.assertEqual(res_wt.get("timeoutKind"), "wait")

    def test_agy_warm_pool_reuse_fingerprint_reaper_and_http_bridge(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from loop import agy_warm_pool as AWP
        from loop import cli_engines as CE

        # 构造模拟官方 AGY stream-json 长连接进程的桩脚本（按行读取 stdin NDJSON 并返回 PID 与轮次计数）
        shim_warm = self._make_py_cli_shim(
            "fake_agy_warm",
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "assert '--input-format' in args and 'stream-json' in args, f'bad args: {args}'\n"
            "assert '-p' not in args, f'must not pass -p in stream-json mode: {args}'\n"
            "sid = 'agy-warm-sid-1'\n"
            "if '--conversation' in args:\n"
            "    sid = args[args.index('--conversation') + 1]\n"
            "turn = 0\n"
            "for raw in sys.stdin:\n"
            "    s = raw.strip()\n"
            "    if not s:\n"
            "        continue\n"
            "    msg = json.loads(s)\n"
            "    assert msg.get('event') == 'user'\n"
            "    turn += 1\n"
            "    if turn == 1:\n"
            "        print(json.dumps({'event': 'init', 'conversation_id': sid}), flush=True)\n"
            "    text = f'PID={os.getpid()} TURN={turn} CONTENT={msg[\"message\"][\"content\"][:40]}'\n"
            "    print(json.dumps({'event': 'result', 'result': {'conversation_id': sid, 'status': 'SUCCESS', 'response': text}}), flush=True)\n",
        )

        # 初始化 Git 仓库以验证 collect_worktree_diff 自动忽略暖会话托管的 .agents/mcp_config.json
        git = _git_exe()
        subprocess.run([git, "init"], cwd=self.work, check=True, capture_output=True)
        subprocess.run([git, "config", "user.email", "t@example.com"], cwd=self.work, check=True, capture_output=True)
        subprocess.run([git, "config", "user.name", "Tester"], cwd=self.work, check=True, capture_output=True)
        (self.work / "hello.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run([git, "add", "."], cwd=self.work, check=True, capture_output=True)
        subprocess.run([git, "commit", "-m", "init"], cwd=self.work, check=True, capture_output=True)

        pool = AWP.AgyWarmPool(ttl_sec=0.8, max_sessions=2, reap_interval_sec=0.15)
        try:
            # 1. 第 1 轮冷启动：轮次进行中持有 .agents/mcp_config.json 覆盖租约且不污染 Git Diff，
            #    轮次完成后立刻释放覆盖文件，同时保留空闲暖进程与常驻令牌供第 2 轮复用
            cfg_path = self.work / ".agents" / "mcp_config.json"
            stream1 = pool.run_turn_stream(
                conversation_id="conv-w1",
                run_id="run-1",
                prompt="first hello",
                cwd=str(self.work),
                exe=str(shim_warm),
                model="Gemini Helium (High)",
                permission_mode="workspace",
                resume_session_id="",
                mcp_endpoint="http://127.0.0.1:19999/api/v2/cli-engines/mcp-call",
                mcp_groups=["core"],
            )
            try:
                first_line1 = next(stream1)
                meta1 = json.loads(first_line1)
                self.assertTrue(meta1["_modot_warm"])
                self.assertFalse(meta1["warmHit"])
                pid1 = meta1["pid"]
                self.assertTrue(cfg_path.is_file())
                self.assertTrue(pool.owns_mcp_config(self.work))
                with mock.patch.dict(os.environ, {"HARNESS_GIT": git}):
                    gd = CE.collect_worktree_diff(self.work)
                self.assertEqual(gd["filesChanged"], 0, msg=f".agents/mcp_config.json 不应污染 Git Diff: {gd}")
                lines1 = [first_line1, *stream1]
            finally:
                stream1.close()
            self.assertFalse(cfg_path.exists())
            self.assertFalse(pool.owns_mcp_config(self.work))

            # 2. 第 2 轮同指纹续跑 -> 暖命中同一 PID，轮次中重新持有覆盖租约、结束后归还，且常驻令牌 runId 刷新为 run-2
            sess_obj = pool._sessions["conv-w1"]
            self.assertTrue(sess_obj.is_alive())
            warm_tok = sess_obj.warm_mcp_token
            self.assertIsNotNone(CE.authorize_mcp_token(warm_tok))
            stream2 = pool.run_turn_stream(
                conversation_id="conv-w1",
                run_id="run-2",
                prompt="second hello",
                cwd=str(self.work),
                exe=str(shim_warm),
                model="Gemini Helium (High)",
                permission_mode="workspace",
                resume_session_id="agy-warm-sid-1",
                mcp_endpoint="http://127.0.0.1:19999/api/v2/cli-engines/mcp-call",
                mcp_groups=["core"],
            )
            try:
                first_line2 = next(stream2)
                meta2 = json.loads(first_line2)
                self.assertTrue(meta2["warmHit"])
                self.assertEqual(meta2["pid"], pid1)
                self.assertTrue(cfg_path.is_file())
                self.assertTrue(pool.owns_mcp_config(self.work))
                lines2 = [first_line2, *stream2]
            finally:
                stream2.close()
            self.assertFalse(cfg_path.exists())
            self.assertFalse(pool.owns_mcp_config(self.work))
            self.assertTrue(any("TURN=2" in ln for ln in lines2))
            self.assertEqual(CE.authorize_mcp_token(warm_tok)["runId"], "run-2")

            # 3. 配置指纹变更（切模型）-> 安全退役旧 PID，新建常驻进程并续接 conversation_id
            lines3 = list(pool.run_turn_stream(
                conversation_id="conv-w1",
                run_id="run-3",
                prompt="third hello",
                cwd=str(self.work),
                exe=str(shim_warm),
                model="Gemini Neon (High)",
                permission_mode="workspace",
                resume_session_id="agy-warm-sid-1",
                mcp_endpoint="http://127.0.0.1:19999/api/v2/cli-engines/mcp-call",
                mcp_groups=["core"],
            ))
            meta3 = json.loads(lines3[0])
            self.assertFalse(meta3["warmHit"])
            self.assertNotEqual(meta3["pid"], pid1)
            self.assertIsNone(CE.authorize_mcp_token(warm_tok))  # 旧常驻令牌已吊销

            # 4. 空闲超 TTL 自动回收进程、吊销令牌并彻底清理 .agents/mcp_config.json
            time.sleep(1.25)
            self.assertEqual(pool.status_snapshot()["count"], 0)
            self.assertFalse((self.work / ".agents" / "mcp_config.json").exists())

            # 5. 端到端 HTTP 流式桥接 /warm-turn + /warm-stop + 端点不可达自动降级 oneshot
            bridge_pool = AWP.AgyWarmPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=5.0)
            try:
                class _MiniWarmHandler(BaseHTTPRequestHandler):
                    def log_message(self, *a):
                        pass

                    def do_POST(self):
                        length = int(self.headers.get("Content-Length") or 0)
                        body = json.loads(self.rfile.read(length).decode("utf-8"))
                        if self.path == "/api/v2/cli-engines/warm-stop":
                            bridge_pool.abort_session(body.get("conversationId") or "")
                            raw = b'{"ok": true}'
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(raw)))
                            self.end_headers()
                            self.wfile.write(raw)
                            return
                        if self.path == "/api/v2/cli-engines/warm-turn":
                            self.send_response(200)
                            self.send_header("Content-Type", "application/x-ndjson")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.close_connection = True
                            for ln in bridge_pool.run_turn_stream(
                                conversation_id=body["conversationId"],
                                run_id=body["runId"],
                                prompt=body["prompt"],
                                cwd=body["cwd"],
                                exe=str(shim_warm),
                                model=body.get("model") or "",
                                effort=body.get("effort") or "",
                                permission_mode=body.get("permissionMode") or "workspace",
                                resume_session_id=body.get("resumeSessionId") or "",
                                mcp_endpoint="",
                                mcp_groups=[],
                            ):
                                self.wfile.write((ln + "\n").encode("utf-8"))
                                self.wfile.flush()
                            return
                        self.send_response(404)
                        self.end_headers()

                srv = ThreadingHTTPServer(("127.0.0.1", 0), _MiniWarmHandler)
                port = srv.server_address[1]
                st = threading.Thread(target=srv.serve_forever, daemon=True)
                st.start()
                try:
                    ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
                    tok = CE.issue_run_mcp_token("conv-http", run_id="r-h1")
                    try:
                        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_warm), True)):
                            r1 = CE.run_cli_turn(
                                engine_id="agy",
                                prompt="http turn 1",
                                cwd=self.work,
                                conversation_id="conv-http",
                                run_id="r-h1",
                                mcp_endpoint=ep,
                                mcp_token=tok,
                            )
                            self.assertTrue(r1["ok"], msg=str(r1))
                            self.assertEqual(r1["metrics"]["mode"], "warm")
                            self.assertFalse(r1["metrics"]["warmHit"])
                            self.assertEqual(r1["externalSessionId"], "agy-warm-sid-1")

                            r2 = CE.run_cli_turn(
                                engine_id="agy",
                                prompt="http turn 2",
                                cwd=self.work,
                                conversation_id="conv-http",
                                run_id="r-h2",
                                resume_session_id=r1["externalSessionId"],
                                mcp_endpoint=ep,
                                mcp_token=tok,
                            )
                            self.assertTrue(r2["ok"], msg=str(r2))
                            self.assertEqual(r2["metrics"]["mode"], "warm")
                            self.assertTrue(r2["metrics"]["warmHit"])
                            self.assertIn("TURN=2", r2["text"])

                        # 暖端点 404 / 不可达时透明回退 oneshot 子进程
                        shim_one = self._make_py_cli_shim(
                            "fake_agy_oneshot",
                            "import json\n"
                            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-fb', 'status': 'SUCCESS', 'response': 'FALLBACK_OK'}}), flush=True)\n",
                        )
                        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_one), True)):
                            rfb = CE.run_cli_turn(
                                engine_id="agy",
                                prompt="fallback test",
                                cwd=self.work,
                                conversation_id="conv-fb",
                                run_id="r-fb",
                                mcp_endpoint=f"http://127.0.0.1:{port}/bad-endpoint/mcp-call",
                                mcp_token=tok,
                            )
                        self.assertTrue(rfb["ok"], msg=str(rfb))
                        self.assertEqual(rfb["metrics"]["mode"], "oneshot")
                        self.assertEqual(rfb["text"], "FALLBACK_OK")

                        # 6. 回归：长思考超过连接建连超时(Connection: close 下 resp.fp.raw._sock.settimeout(None))不断流，
                        #    且 _modot_warm_ping 保活心跳不会干扰三层空闲超时熔断
                        import http.client as _hc
                        orig_http_conn = _hc.HTTPConnection
                        shim_slow = self._make_py_cli_shim(
                            "fake_agy_slow_think",
                            "import json, sys, time\n"
                            "for raw in sys.stdin:\n"
                            "    s = raw.strip()\n"
                            "    if not s: continue\n"
                            "    msg = json.loads(s)\n"
                            "    print(json.dumps({'event': 'init', 'conversation_id': 'sid-slow-1'}), flush=True)\n"
                            "    if 'SILENT_FOREVER' in msg['message']['content']:\n"
                            "        time.sleep(6.0)\n"
                            "    else:\n"
                            "        time.sleep(1.1)\n"
                            "        print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-slow-1', 'status': 'SUCCESS', 'response': 'SLOW_THINK_OK'}}), flush=True)\n",
                        )

                        class _SlowWarmHandler(BaseHTTPRequestHandler):
                            def log_message(self, *a):
                                pass

                            def do_POST(self):
                                length = int(self.headers.get("Content-Length") or 0)
                                body = json.loads(self.rfile.read(length).decode("utf-8"))
                                if self.path == "/api/v2/cli-engines/warm-stop":
                                    bridge_pool.abort_session(body.get("conversationId") or "")
                                    raw = b'{"ok": true}'
                                    self.send_response(200)
                                    self.send_header("Content-Type", "application/json")
                                    self.send_header("Content-Length", str(len(raw)))
                                    self.end_headers()
                                    self.wfile.write(raw)
                                    return
                                if self.path == "/api/v2/cli-engines/warm-turn":
                                    self.send_response(200)
                                    self.send_header("Content-Type", "application/x-ndjson")
                                    self.send_header("Connection", "close")
                                    self.end_headers()
                                    self.close_connection = True
                                    from loop import cli_warm_pool as CWP
                                    with mock.patch.object(CWP, "_HEARTBEAT_INTERVAL_SEC", 0.15):
                                        for ln in bridge_pool.run_turn_stream(
                                            conversation_id=body["conversationId"],
                                            run_id=body["runId"],
                                            prompt=body["prompt"],
                                            cwd=body["cwd"],
                                            exe=str(shim_slow),
                                            permission_mode="workspace",
                                            resume_session_id=body.get("resumeSessionId") or "",
                                            mcp_endpoint="",
                                            mcp_groups=[],
                                        ):
                                            try:
                                                self.wfile.write((ln + "\n").encode("utf-8"))
                                                self.wfile.flush()
                                            except OSError:
                                                break
                                    return
                                self.send_response(404)
                                self.end_headers()

                        slow_srv = ThreadingHTTPServer(("127.0.0.1", 0), _SlowWarmHandler)
                        slow_port = slow_srv.server_address[1]
                        threading.Thread(target=slow_srv.serve_forever, daemon=True).start()
                        try:
                            slow_ep = f"http://127.0.0.1:{slow_port}/api/v2/cli-engines/mcp-call"
                            # 故意把初始建连 socket timeout 压缩到 0.4s，验证 1.1s 长思考不会误触 TimeoutError
                            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_slow), True)), \
                                 mock.patch.object(_hc, "HTTPConnection", side_effect=lambda h, p, timeout=15.0: orig_http_conn(h, p, timeout=0.4)):
                                rs = CE.run_cli_turn(
                                    engine_id="agy",
                                    prompt="normal long think",
                                    cwd=self.work,
                                    conversation_id="conv-slow-1",
                                    run_id="r-slow-1",
                                    mcp_endpoint=slow_ep,
                                    mcp_token=tok,
                                    timeout_sec=4.0,
                                )
                            self.assertTrue(rs["ok"], msg=f"长思考不应因 15s 建连 socket 超时中断: {rs}")
                            self.assertEqual(rs["text"], "SLOW_THINK_OK")

                            # 验证 _modot_warm_ping 每 0.15s 心跳不会骗过 timeout_sec=0.8 的空闲熔断
                            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_slow), True)):
                                r_to = CE.run_cli_turn(
                                    engine_id="agy",
                                    prompt="SILENT_FOREVER",
                                    cwd=self.work,
                                    conversation_id="conv-slow-2",
                                    run_id="r-slow-2",
                                    mcp_endpoint=slow_ep,
                                    mcp_token=tok,
                                    timeout_sec=0.8,
                                    wait_timeout_sec=2.0,
                                )
                            self.assertFalse(r_to["ok"])
                            self.assertEqual(r_to.get("code"), "timeout")
                            self.assertEqual(r_to.get("timeoutKind"), "idle")
                        finally:
                            slow_srv.shutdown()
                            slow_srv.server_close()

                        # 7. 验证 _read_tail_lines 对大文件仅 O(1) 读取尾部，避免数十 MB/数 GB rollout OOM
                        big_f = self.tmp / "big_rollout.jsonl"
                        with big_f.open("wb") as fp:
                            fp.write((b'{"pad":"' + b"x" * 1000 + b'"}\n') * 3000)
                            fp.write(b'{"payload":{"rate_limits":{"primary":{"used_percent":12}}}}\n')
                        tail_lines = CE._read_tail_lines(big_f, max_bytes=32 * 1024, max_lines=10)
                        self.assertTrue(any('"used_percent":12' in ln for ln in tail_lines))
                        self.assertLessEqual(len(tail_lines), 10)
                    finally:
                        CE.revoke_mcp_session_token(tok)
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                bridge_pool.shutdown_all()
        finally:
            pool.shutdown_all()

    def test_async_subagent_liveness_probe_and_transient_classifier(self):
        """验证异步子代理等待态免疫、工作区写入/子进程 CPU 活性自动延展、以及瞬态故障退避分类。"""
        from loop import cli_engines as CE

        # 1. invoke_subagent 立刻返回 DONE 后父进程静默等子代理 > idle timeout，应自动切入长等待档而不误杀
        t_scale = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))
        sub_idle_t = round(2.8 * t_scale, 2)
        sub_sleep_t = round(3.8 * t_scale, 2)
        shim_sub = self._make_py_cli_shim(
            "fake_agy_subagent",
            "import json, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-sub-1'}), flush=True)\n"
            "print(json.dumps({'event': 'step_update', 'step_update': {'step_index': 1, 'state': 'DONE', 'step_type': 'tool', 'tool_name': 'invoke_subagent', 'tool_info': {'name': 'invoke_subagent', 'output': 'Created subagent'}}}), flush=True)\n"
            f"time.sleep({sub_sleep_t})\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-sub-1', 'status': 'SUCCESS', 'response': 'SUBAGENT_DONE'}}), flush=True)\n",
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_sub), True)):
            res_sub = CE.run_cli_turn(
                engine_id="agy",
                prompt="spawn subagent",
                cwd=self.work,
                conversation_id="c-sub",
                run_id="r-sub",
                timeout_sec=sub_idle_t,
                wait_timeout_sec=round(10.0 * t_scale, 2),
            )
        self.assertTrue(res_sub.get("ok"), msg=str(res_sub))
        self.assertEqual(res_sub.get("text"), "SUBAGENT_DONE")
        self.assertGreaterEqual(res_sub["metrics"]["waitSteps"], 1)

        # 2. stdout 静默超过 idle timeout，但工作区目录持续有新文件落盘 -> 活性探针应自动延展窗口而不误杀
        work_live = self.tmp / "live_writes_ws"
        work_live.mkdir(parents=True, exist_ok=True)
        fs_idle_t = round(2.8 * t_scale, 2)
        shim_fs = self._make_py_cli_shim(
            "fake_agy_fs_write",
            "import json, time\n"
            "from pathlib import Path\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-fs-1'}), flush=True)\n"
            f"time.sleep({round(1.3 * t_scale, 2)})\n"
            "(Path('progress_1.js')).write_text('ok1', encoding='utf-8')\n"
            f"time.sleep({round(2.3 * t_scale, 2)})\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-fs-1', 'status': 'SUCCESS', 'response': 'FS_ALIVE_OK'}}), flush=True)\n",
        )
        ir_events = []
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_fs), True)):
            res_fs = CE.run_cli_turn(
                engine_id="agy",
                prompt="write files silently",
                cwd=work_live,
                conversation_id="c-fs",
                run_id="r-fs",
                on_ir=ir_events.append,
                timeout_sec=fs_idle_t,
                wait_timeout_sec=round(10.0 * t_scale, 2),
            )
        self.assertTrue(res_fs.get("ok"), msg=str(res_fs))
        self.assertEqual(res_fs.get("text"), "FS_ALIVE_OK")
        self.assertGreaterEqual(res_fs["metrics"]["livenessExtensions"], 1)
        self.assertTrue(any(ev.get("type") == "attention" and ev.get("level") == "info" for ev in ir_events))

        # 3. stdout 静默超过 idle timeout，但进程树 CPU 正在密集计算 -> 活性探针应延展窗口而不误杀
        work_cpu = self.tmp / "cpu_active_ws"
        work_cpu.mkdir(parents=True, exist_ok=True)
        cpu_idle_t = round(2.4 * t_scale, 2)
        cpu_work_t = round(3.4 * t_scale, 2)
        shim_cpu = self._make_py_cli_shim(
            "fake_agy_cpu_busy",
            "import hashlib, json, os, threading, time\n"
            "print(json.dumps({'event': 'init', 'conversation_id': 'sid-cpu-1'}), flush=True)\n"
            f"t_end = time.monotonic() + {cpu_work_t}\n"
            "def _burn():\n"
            "    d = b'0'\n"
            "    while time.monotonic() < t_end:\n"
            "        d = hashlib.pbkdf2_hmac('sha256', d, b'modot-cpu', 15000)\n"
            "n_workers = min(6, max(2, os.cpu_count() or 4))\n"
            "threads = [threading.Thread(target=_burn) for _ in range(n_workers)]\n"
            "for th in threads:\n"
            "    th.start()\n"
            "for th in threads:\n"
            "    th.join()\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sid-cpu-1', 'status': 'SUCCESS', 'response': 'CPU_OK_1'}}), flush=True)\n",
        )
        with mock.patch.object(CE, "detect_executable", return_value=(str(shim_cpu), True)):
            res_cpu = CE.run_cli_turn(
                engine_id="agy",
                prompt="busy cpu",
                cwd=work_cpu,
                conversation_id="c-cpu",
                run_id="r-cpu",
                timeout_sec=cpu_idle_t,
                wait_timeout_sec=round(10.0 * t_scale, 2),
            )
        self.assertTrue(res_cpu.get("ok"), msg=str(res_cpu))
        self.assertTrue((res_cpu.get("text") or "").startswith("CPU_OK_"))
        self.assertGreaterEqual(res_cpu["metrics"]["livenessExtensions"], 1)

        # 4. 瞬态故障分类器：503 / 429 / 断流 / 带 sessionId 的 idle 超时可重试；账单上限 / 鉴权 / 停止 / wall 超时严禁重试
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "error": "HTTP 503 No capacity available"})[0])
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "error": "429 Too Many Requests"})[0])
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "error": "warm stream interrupted (ConnectionResetError)"})[0])
        self.assertTrue(CE.classify_cli_transient_failure({"ok": False, "code": "timeout", "timeoutKind": "idle", "externalSessionId": "sid-123"})[0])

        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "code": "timeout", "timeoutKind": "idle", "externalSessionId": ""})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "code": "timeout", "timeoutKind": "wall", "externalSessionId": "sid-123"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "code": "timeout", "timeoutKind": "wait", "externalSessionId": "sid-123"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "stopped": True, "error": "503"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "error": "429 RESOURCE_EXHAUSTED: Your project has exceeded its monthly spending cap"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "error": "401 Unauthorized invalid api key"})[0])
        self.assertFalse(CE.classify_cli_transient_failure({"ok": False, "error": "AGY 在当前权限档位下被拒绝执行动作"})[0])

    def test_auto_permission_mode_maps_to_native_auto_across_cli_engines(self):
        """回归测试：「帮我批准」（auto/workspace）在 AGY/WorkBuddy/Grok 单次与暖池均映射为官方原生 auto 档，避免无头拒绝命令行。"""
        from loop import cli_engines as CE, cli_warm_pool as WP

        ws = self.tmp / "perm_auto_ws"
        ws.mkdir(parents=True, exist_ok=True)

        agy = CE.get_adapter("agy")
        wb = CE.get_adapter("workbuddy")
        grok = CE.get_adapter("grok")

        for pm in ("auto", "workspace"):
            agy_argv, _ = agy.build_command("agy.exe", prompt="hi", cwd=str(ws), permission_mode=pm)
            self.assertEqual(agy_argv[agy_argv.index("--mode") + 1], "auto")
            self.assertIn("--sandbox", agy_argv)
            self.assertNotIn("accept-edits", agy_argv)

            agy_warm = WP.build_agy_warm_command("agy.exe", cwd=str(ws), permission_mode=pm)
            self.assertEqual(agy_warm[agy_warm.index("--mode") + 1], "auto")
            self.assertIn("--sandbox", agy_warm)
            self.assertNotIn("accept-edits", agy_warm)

            wb_argv, _ = wb.build_command("codebuddy.cmd", prompt="hi", cwd=str(ws), permission_mode=pm)
            self.assertEqual(wb_argv[wb_argv.index("--permission-mode") + 1], "auto")
            self.assertNotIn("acceptEdits", wb_argv)

            wb_warm = WP.build_workbuddy_warm_command("codebuddy.cmd", cwd=str(ws), permission_mode=pm)
            self.assertEqual(wb_warm[wb_warm.index("--permission-mode") + 1], "auto")
            self.assertNotIn("acceptEdits", wb_warm)

            grok_argv, _ = grok.build_command("grok.exe", prompt="hi", cwd=str(ws), permission_mode=pm)
            self.assertEqual(grok_argv[grok_argv.index("--permission-mode") + 1], "auto")
            self.assertNotIn("acceptEdits", grok_argv)

        # 确认其余档位未受影响：readonly -> plan，ask -> default/--sandbox，full -> bypass/dangerously-skip-permissions
        agy_ro, _ = agy.build_command("agy.exe", prompt="hi", cwd=str(ws), permission_mode="readonly")
        self.assertEqual(agy_ro[agy_ro.index("--mode") + 1], "plan")
        agy_full, _ = agy.build_command("agy.exe", prompt="hi", cwd=str(ws), permission_mode="full")
        self.assertIn("--dangerously-skip-permissions", agy_full)
        wb_full, _ = wb.build_command("codebuddy.cmd", prompt="hi", cwd=str(ws), permission_mode="full")
        self.assertEqual(wb_full[wb_full.index("--permission-mode") + 1], "bypassPermissions")
        grok_full, _ = grok.build_command("grok.exe", prompt="hi", cwd=str(ws), permission_mode="full")
        self.assertEqual(grok_full[grok_full.index("--permission-mode") + 1], "bypassPermissions")

        # 方案 A 护栏：Codex 单次 exec 降级到 ask 档严格锁定 read-only，严禁静默写工作区
        codex = CE.get_adapter("codex")
        cx_ask, _ = codex.build_command("codex.exe", prompt="hi", cwd=str(ws), permission_mode="ask")
        self.assertEqual(cx_ask[cx_ask.index("-s") + 1], "read-only")

    def test_plan_a_and_b_bidirectional_cli_approval_bridge_and_grok_headless_error(self):
        """方案 A+B 端到端测试：ACP（AGY/WorkBuddy）与 Codex app-server 在 ask 档真实触发 Modot 审批卡并按用户决定放行/拒绝；Grok 无头拒权给出清晰中文提示。"""
        from loop import cli_engines as CE, codex_app_server_pool as CAP, permissions as PERM, workbench as W
        from loop.engines import approval_bridge as AB

        home_dir = self.tmp / "modot_appr_home"
        home_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"HARNESS_DATA": str(home_dir)}):
            # 1. 方案 A：Grok 无头权限拒绝 stderr 转清晰中文报错，且即使 rc=0 无正文也判定失败
            shim_grok_deny = self._make_py_cli_shim(
                "fake_grok_deny",
                "import sys\n"
                "sys.stderr.write('permission required: Write `hello.txt` was not run, as a headless run cannot ask for approval\\n')\n"
                "sys.stderr.flush()\n",
            )
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_grok_deny), True)):
                res_gd = CE.run_cli_turn(
                    engine_id="grok",
                    prompt="write hello",
                    cwd=self.work,
                    conversation_id="c-grok-ask",
                    run_id="r-grok-ask",
                    permission_mode="ask",
                    timeout_sec=10.0,
                )
            self.assertFalse(res_gd.get("ok"), msg=str(res_gd))
            self.assertIn("Grok CLI", res_gd.get("error") or "")
            self.assertIn("帮我批准", res_gd.get("error") or "")

            # 2. 方案 B (ACP)：AGY ask 档走 ACP 协议，收到 session/request_permission -> 在 SQLite 生成 pending 审批卡 ->
            #    用户批准后返回 optionId='allow'，拒绝后返回 optionId='deny'，Modot MCP 工具直通不二次弹窗！
            cid_acp = "conv-acp-ask-1"
            rid_acp = "run-acp-ask-1"
            PERM.save_new_chat_profile(cid_acp, {"mode": "ask", "sandboxMode": "workspace-write", "sandboxDraft": False, "revision": 1})

            shim_acp = self._make_py_cli_shim(
                "fake_agy_acp",
                "import json, sys\n"
                "def send(o): print(json.dumps(o, ensure_ascii=False), flush=True)\n"
                "for raw in sys.stdin:\n"
                "    s = raw.strip()\n"
                "    if not s: continue\n"
                "    m = json.loads(s)\n"
                "    meth = m.get('method')\n"
                "    mid = m.get('id')\n"
                "    if meth == 'initialize':\n"
                "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1, 'agentCapabilities': {}}})\n"
                "    elif meth == 'session/new':\n"
                "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 'acp-sid-42', 'models': {'currentModelId': 'gemini-4-neon-high', 'availableModels': [{'modelId': 'gemini-4-neon-high', 'name': 'Gemini Neon (High)'}]}}})\n"
                "    elif meth == 'session/prompt':\n"
                "        # 先发一次 Modot MCP 请求（应自动直通不弹审批卡）\n"
                "        send({'jsonrpc': '2.0', 'id': 'p_mcp', 'method': 'session/request_permission', 'params': {'sessionId': 'acp-sid-42', 'toolCall': {'name': 'call_mcp_tool', 'args': {'ServerName': 'modot', 'ToolName': 'modot_list_engines'}}, 'options': [{'optionId': 'allow', 'kind': 'allow_once'}, {'optionId': 'deny', 'kind': 'reject_once'}]}})\n"
                "        r_mcp = json.loads(sys.stdin.readline())\n"
                "        # 再发一次原生 run_command 请求（应弹出 Modot 审批卡）\n"
                "        send({'jsonrpc': '2.0', 'id': 'p_cmd', 'method': 'session/request_permission', 'params': {'sessionId': 'acp-sid-42', 'toolCall': {'name': 'run_command', 'kind': 'execute', 'title': 'echo HI', 'rawInput': {'CommandLine': 'echo HI'}}, 'options': [{'optionId': 'allow', 'kind': 'allow_once'}, {'optionId': 'deny', 'kind': 'reject_once'}]}})\n"
                "        r_cmd = json.loads(sys.stdin.readline())\n"
                "        opt1 = ((r_mcp.get('result') or {}).get('outcome') or {}).get('optionId')\n"
                "        opt2 = ((r_cmd.get('result') or {}).get('outcome') or {}).get('optionId')\n"
                "        send({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': f'MCP={opt1};CMD={opt2}'}}}})\n"
                "        send({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn', 'usage': {'inputTokens': 100, 'outputTokens': 20}}})\n"
                "        break\n",
            )

            seen_actions: list[dict] = []

            def _auto_approve_human_worker():
                deadline = time.monotonic() + 8.0
                while time.monotonic() < deadline:
                    _, data = PERM.route("GET", [], None, {"view": "requests"})
                    for row in data.get("requests") or []:
                        if row.get("sessionId") == cid_acp and row.get("state") == "pending":
                            _, det = PERM.route("GET", [row["id"]], None)
                            seen_actions.append(det.get("action") or {})
                            PERM.route("POST", [row["id"]], {"decision": "allow", "fingerprint": row["fingerprint"]})
                            return
                    time.sleep(0.08)

            t_human = threading.Thread(target=_auto_approve_human_worker, daemon=True)
            t_human.start()
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_acp), True)):
                res_acp = CE.run_cli_turn(
                    engine_id="agy",
                    prompt="run echo",
                    cwd=self.work,
                    conversation_id=cid_acp,
                    run_id=rid_acp,
                    permission_mode="ask",
                    timeout_sec=15.0,
                )
            t_human.join(timeout=2.0)
            self.assertTrue(res_acp.get("ok"), msg=str(res_acp))
            self.assertEqual(res_acp.get("metrics", {}).get("mode"), "acp")
            self.assertEqual(res_acp.get("externalSessionId"), "acp-sid-42")
            self.assertEqual(res_acp.get("text"), "MCP=allow;CMD=allow")
            self.assertEqual(len(seen_actions), 1, "Modot MCP 不应二次弹窗，仅原生 run_command 弹 1 张审批卡")
            self.assertEqual(seen_actions[0].get("kind"), "cli-tool-approval")
            self.assertEqual(seen_actions[0].get("command"), "echo HI")

            # 3. 方案 B (Codex app-server)：ask 档传 approvalPolicy='untrusted'，且 handle_server_request 桥接审批卡并返回 acceptForSession / decline
            cid_cx = "conv-cx-ask-1"
            rid_cx = "run-cx-ask-1"
            PERM.save_new_chat_profile(cid_cx, {"mode": "ask", "sandboxMode": "workspace-write", "sandboxDraft": False, "revision": 1})
            sent_replies: list[dict] = []
            import io as _io
            fake_proc = mock.MagicMock()
            fake_proc.poll.return_value = 0
            fake_proc.stdin = _io.StringIO()
            fake_proc.stdout = _io.StringIO("")
            fake_proc.stderr = _io.StringIO("")
            sess = CAP.CodexAppServerSession(
                conversation_id=cid_cx,
                fingerprint=("codex",),
                cwd=str(self.work),
                model="",
                permission_mode="ask",
                proc=fake_proc,
                warm_mcp_token="",
            )
            sess.current_run_id = rid_cx
            sess.send_response = lambda req_id, result=None, error=None: sent_replies.append({"id": req_id, "result": result, "error": error})

            # 3a. 用户点「拒绝」-> 返回 decline
            def _deny_cx():
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    _, data = PERM.route("GET", [], None, {"view": "requests"})
                    for row in data.get("requests") or []:
                        if row.get("sessionId") == cid_cx and row.get("state") == "pending":
                            PERM.route("POST", [row["id"]], {"decision": "deny", "fingerprint": row["fingerprint"], "note": "先别删"})
                            return
                    time.sleep(0.06)

            td = threading.Thread(target=_deny_cx, daemon=True)
            td.start()
            sess.handle_server_request({
                "id": 7,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "rm -rf build", "cwd": str(self.work), "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"]},
            })
            td.join(timeout=2.0)
            self.assertEqual(sent_replies[-1]["result"], {"decision": "decline"})

            # 3b. 用户点「本会话允许」-> 返回 acceptForSession
            def _allow_sess_cx():
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl:
                    _, data = PERM.route("GET", [], None, {"view": "requests"})
                    for row in data.get("requests") or []:
                        if row.get("sessionId") == cid_cx and row.get("state") == "pending":
                            PERM.route("POST", [row["id"]], {"decision": "allow_session", "fingerprint": row["fingerprint"]})
                            return
                    time.sleep(0.06)

            ta = threading.Thread(target=_allow_sess_cx, daemon=True)
            ta.start()
            sess.handle_server_request({
                "id": 8,
                "method": "item/commandExecution/requestApproval",
                "params": {"command": "pytest", "cwd": str(self.work), "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"]},
            })
            ta.join(timeout=2.0)
            self.assertEqual(sent_replies[-1]["result"], {"decision": "acceptForSession"})
            sess.close()

    def test_mcp_server_strips_nested_images_and_compacts_large_png(self):
        """回归测试（合入 cf27e459）：递归剥离嵌套截图 data_url 并压缩大图为 JPEG，防止外部 CLI 回执过载。"""
        import base64
        import io as _io
        from PIL import Image
        from loop import modot_mcp_server as MCP

        raw_pixels = os.urandom(1400 * 900 * 4)
        big_im = Image.frombytes("RGBA", (1400, 900), raw_pixels)
        buf = _io.BytesIO()
        big_im.save(buf, format="PNG")
        big_png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        self.assertGreater(len(big_png_b64), 100_000)

        payload = {
            "ok": True,
            "targetId": "win:1:2",
            "image": {"name": "win.png", "width": 1400, "height": 900, "data_url": f"data:image/png;base64,{big_png_b64}"},
            "diffImage": {"data_url": f"data:image/png;base64,{big_png_b64}"},
        }
        srv = MCP.ModotMcpServer(groups=["desktop"], call_handler=lambda name, args: payload)
        resp = srv.handle_message({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "desktop_observe", "arguments": {"target_id": "win:1:2"}},
        })
        self.assertIsNotNone(resp)
        content = resp["result"]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertNotIn("data:image/png;base64,", content[0]["text"])
        text_obj = json.loads(content[0]["text"])
        self.assertTrue(text_obj["image"].get("mcpCompacted"))
        img_blocks = [c for c in content if c.get("type") == "image"]
        self.assertGreaterEqual(len(img_blocks), 1)
        self.assertEqual(img_blocks[0]["mimeType"], "image/jpeg")
        self.assertLessEqual(len(img_blocks[0]["data"]), MCP._DEFAULT_MCP_IMAGE_HARD_CAP_B64)


if __name__ == "__main__":
    unittest.main()
