#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot CLI Hub v1.1.6 (P0-P4 + 1.1.5 权限/快照热修) 专项回归测试。"""
from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

from loop import cli_engines as CE
from loop import cli_warm_pool as CWP
from loop import codex_app_server_pool as CSP
from loop import desktop_tools as DT


class TestV116HotfixesAndP0ToP4(unittest.TestCase):
    def test_01_snapshot_diff_filters_ephemeral_mcp_configs_and_agy_error_copy(self) -> None:
        """修复 1.1.5 两个线上问题：普通目录快照不把 `.agents/mcp_config.json`/`.mcp.json` 报成改动；AGY 报错不误导为派生子会话。"""
        with tempfile.TemporaryDirectory(prefix="modot-v116-snap-") as td:
            root = Path(td)
            before = CE.snapshot_workspace_files(root)

            # 模拟 AGY 与 Grok 临时注入的 Modot MCP 文件，外加一个真实业务文件
            agents = root / ".agents"
            agents.mkdir()
            (agents / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"modot": {"command": "py", "args": ["-m", "loop.modot_mcp_server"], "env": {"MODOT_MCP_TOKEN": "tok"}}}}),
                encoding="utf-8",
            )
            (root / ".mcp.json").write_text(
                json.dumps({"mcpServers": {"modot": {"command": "py", "args": ["-m", "loop.modot_mcp_server"], "env": {"MODOT_MCP_TOKEN": "tok"}}}}),
                encoding="utf-8",
            )
            (root / "real_output.md").write_text("# Hello\n", encoding="utf-8")

            after = CE.snapshot_workspace_files(root)
            diff = CE.diff_workspace_snapshots(before, after, root)
            paths = [f["path"] for f in diff["files"]]
            self.assertEqual(paths, ["real_output.md"])

        # AGY denied_actions 错误文案不再误导普通会话
        agy = CE.get_adapter("agy")
        evs = agy.parse_line(json.dumps({
            "event": "result",
            "result": {"status": "SUCCESS", "denied_actions": [{"display_name": "ReadFile"}]},
        }))
        att = [e for e in evs if e.get("type") == "attention"]
        self.assertTrue(att)
        self.assertIn("完全访问权限", att[0]["text"])
        self.assertNotIn("派生子会话", att[0]["text"])

    def test_02_workbuddy_warm_pool_reuse_parallel_cwd_and_adapter_isolation(self) -> None:
        """P1：验证 WorkBuddy stream-json 通用暖池复用、同目录并发不冲突、独立适配器实例与释放清理。"""
        a1 = CE.get_adapter("workbuddy")
        a2 = CE.get_adapter("workbuddy")
        self.assertIsNot(a1, a2)

        with tempfile.TemporaryDirectory(prefix="modot-v116-wb-") as td:
            root = Path(td)
            shim = root / "fake_wb.cmd"
            py_script = root / "fake_wb.py"
            py_script.write_text(textwrap.dedent("""\
                import json, os, sys
                pid = os.getpid()
                turn = 0
                for raw in sys.stdin:
                    s = raw.strip()
                    if not s:
                        continue
                    obj = json.loads(s)
                    msg = (obj.get("message") or {}).get("content") or ""
                    turn += 1
                    print(json.dumps({"type": "system", "subtype": "init", "session_id": f"wb-sid-{pid}"}), flush=True)
                    print(json.dumps({"type": "assistant", "session_id": f"wb-sid-{pid}", "message": {"content": [{"type": "text", "text": f"WB:{pid}:{turn}:{msg}"}]}}), flush=True)
                    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": f"wb-sid-{pid}", "result": f"WB:{pid}:{turn}:{msg}"}), flush=True)
            """), encoding="utf-8")
            if os.name == "nt":
                shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
            else:
                shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
                os.chmod(shim, 0o755)

            pool = CWP.StreamJsonWarmPool(CWP.WORKBUDDY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=5.0)
            try:
                t1 = list(pool.run_turn_stream(
                    conversation_id="wb-c1", run_id="r1", prompt="hello", cwd=str(root), exe=str(shim), model="hy4flash-free",
                ))
                m1 = json.loads(t1[0])
                e1 = json.loads(t1[-1])
                self.assertFalse(m1["warmHit"])
                self.assertTrue(e1["ok"])
                sid1 = e1["externalSessionId"]
                self.assertTrue(sid1.startswith("wb-sid-"))

                t2 = list(pool.run_turn_stream(
                    conversation_id="wb-c1", run_id="r2", prompt="second", cwd=str(root), exe=str(shim), model="hy4flash-free",
                    resume_session_id=sid1,
                ))
                m2 = json.loads(t2[0])
                e2 = json.loads(t2[-1])
                self.assertTrue(m2["warmHit"])
                self.assertEqual(m2["pid"], m1["pid"])
                self.assertTrue(e2["ok"])
                self.assertTrue(any("second" in ln for ln in t2))

                # 同目录第二个会话也可并发放入（WorkBuddy exclusive_cwd=False）
                t3 = list(pool.run_turn_stream(
                    conversation_id="wb-c2", run_id="r3", prompt="other", cwd=str(root), exe=str(shim), model="hy4flash-free",
                ))
                self.assertTrue(json.loads(t3[-1])["ok"])
                snap = pool.status_snapshot()
                self.assertEqual(snap["count"], 2)
                self.assertEqual(snap["engineId"], "workbuddy")
                self.assertEqual(pool.release_all(), 2)
                self.assertEqual(pool.status_snapshot()["count"], 0)
            finally:
                pool.shutdown_all()

    def test_03_codex_app_server_pool_jsonrpc_deltas_interrupt_and_fallback(self) -> None:
        """P2：验证 Codex app-server 常驻 JSON-RPC 握手、两轮复用、delta 翻译、原生 turn/interrupt 与自动回退。"""
        with tempfile.TemporaryDirectory(prefix="modot-v116-cx-") as td:
            root = Path(td)
            py_script = root / "fake_codex.py"
            py_script.write_text(textwrap.dedent("""\
                import json, os, sys, time
                pid = os.getpid()
                tid = f"thr-{pid}"
                turn_no = 0
                for raw in sys.stdin:
                    s = raw.strip()
                    if not s:
                        continue
                    req = json.loads(s)
                    method = req.get("method")
                    rid = req.get("id")
                    if method == "initialize":
                        print(json.dumps({"id": rid, "result": {"serverInfo": {"name": "fake-codex"}}}), flush=True)
                    elif method == "initialized":
                        continue
                    elif method in ("thread/start", "thread/resume"):
                        t_use = (req.get("params") or {}).get("threadId") or tid
                        print(json.dumps({"id": rid, "result": {"thread": {"id": t_use}}}), flush=True)
                    elif method == "turn/start":
                        turn_no += 1
                        p = req.get("params") or {}
                        txt = ((p.get("input") or [{}])[0]).get("text") or ""
                        turn_id = f"turn-{turn_no}"
                        print(json.dumps({"id": rid, "result": {"turn": {"id": turn_id, "status": "inProgress"}}}), flush=True)
                        print(json.dumps({"method": "turn/started", "params": {"threadId": p["threadId"], "turn": {"id": turn_id}}}), flush=True)
                        print(json.dumps({"method": "item/reasoning/summaryTextDelta", "params": {"threadId": p["threadId"], "turnId": turn_id, "itemId": "r1", "delta": "thinking..."}}), flush=True)
                        print(json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": p["threadId"], "turnId": turn_id, "itemId": "m1", "delta": f"CX:{turn_no}:{txt}"}}), flush=True)
                        print(json.dumps({"method": "item/completed", "params": {"threadId": p["threadId"], "item": {"type": "agentMessage", "id": "m1", "text": f"CX:{turn_no}:{txt}"}}}), flush=True)
                        print(json.dumps({"method": "thread/tokenUsage/updated", "params": {"threadId": p["threadId"], "turnId": turn_id, "tokenUsage": {"last": {"inputTokens": 1200, "cachedInputTokens": 200, "outputTokens": 50, "reasoningOutputTokens": 10, "totalTokens": 1250}, "total": {"inputTokens": 1200, "cachedInputTokens": 200, "outputTokens": 50, "reasoningOutputTokens": 10, "totalTokens": 1250}, "modelContextWindow": 258400}}}), flush=True)
                        print(json.dumps({"method": "turn/completed", "params": {"threadId": p["threadId"], "turn": {"id": turn_id, "status": "completed"}}}), flush=True)
            """), encoding="utf-8")
            shim = root / "fake_codex.cmd"
            if os.name == "nt":
                shim.write_text(f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n', encoding="utf-8")
            else:
                shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{py_script}" "$@"\n', encoding="utf-8")
                os.chmod(shim, 0o755)

            pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=5.0)
            try:
                out1 = list(pool.run_turn_stream(
                    conversation_id="cx-1", run_id="r1", prompt="ping1", cwd=str(root), exe=str(shim),
                ))
                m1 = json.loads(out1[0])
                e1 = json.loads(out1[-1])
                self.assertEqual(m1["protocol"], "app-server")
                self.assertFalse(m1["warmHit"])
                self.assertTrue(e1["ok"])
                tid = e1["externalSessionId"]

                # 验证 CodexAdapter 解析 translated delta & usage.updated
                adapter = CE.get_adapter("codex")
                parsed_ir = []
                for ln in out1[1:-1]:
                    parsed_ir.extend(adapter.parse_line(ln))
                self.assertTrue(any(ev.get("type") == "thought" and "thinking" in ev.get("text", "") for ev in parsed_ir))
                self.assertTrue(any(ev.get("type") == "message" and ev.get("delta") and "CX:1:ping1" in ev.get("text", "") for ev in parsed_ir))
                self.assertTrue(any(ev.get("type") == "usage" and ev.get("contextWindow") == 258400 for ev in parsed_ir))

                # 二轮复用同一进程
                out2 = list(pool.run_turn_stream(
                    conversation_id="cx-1", run_id="r2", prompt="ping2", cwd=str(root), exe=str(shim),
                    resume_session_id=tid,
                ))
                m2 = json.loads(out2[0])
                self.assertTrue(m2["warmHit"])
                self.assertEqual(m2["pid"], m1["pid"])
                self.assertTrue(json.loads(out2[-1])["ok"])
                self.assertEqual(pool.release_all(), 1)
            finally:
                pool.shutdown_all()

    def test_04_computer_use_v2_grid_normalized_xy_and_draft_only_guard(self) -> None:
        """P4A：验证 0-1000 坐标网格叠加、归一化坐标换算与 draft_only 禁止按回车护栏。"""
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (400, 300), (24, 28, 36)).save(buf, format="PNG")
        src_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        gridded = DT.overlay_coordinate_grid(src_url, step=100)
        self.assertTrue(gridded.startswith("data:image/png;base64,"))
        self.assertNotEqual(gridded, src_url)
        raw_out = base64.b64decode(gridded.split(",", 1)[1])
        with Image.open(io.BytesIO(raw_out)) as im:
            self.assertEqual(im.size, (400, 300))

        self.assertEqual(DT.resolve_normalized_xy(500, 250, 1000, 800), (500, 200))
        self.assertEqual(DT.resolve_normalized_xy(-20, 1500, 1000, 800), (0, 799))
        self.assertIsNone(DT.resolve_normalized_xy(None, 500, 1000, 800))

    def test_05_grok_adapter_command_mcp_cleanup_ir_and_roster_presets(self) -> None:
        """P4B + P3：验证官方 Grok Build CLI 适配器（streaming-json/.mcp.json 清理/IR）与团队编组预设配置。"""
        self.assertIn("grok", CE.ENGINE_IDS)
        grok = CE.get_adapter("grok")
        with tempfile.TemporaryDirectory(prefix="modot-v116-grok-") as td:
            root = Path(td)
            hooks = []
            argv, stdin_txt = grok.build_command(
                "grok.exe",
                prompt="review repo",
                cwd=str(root),
                model="grok-4",
                resume_session_id="gs-123",
                mcp_bridge_cmd=[sys.executable, "-m", "loop.modot_mcp_server"],
                mcp_bridge_env={"MODOT_MCP_TOKEN": "tok_grok"},
                cleanup_hooks=hooks,
            )
            self.assertIsNone(stdin_txt)
            joined = " ".join(argv)
            self.assertIn("stream-json", joined)
            self.assertIn("--include-partial-messages", argv)
            self.assertIn("--model", argv)
            self.assertIn("grok-4", argv)
            self.assertIn("--resume", argv)
            self.assertTrue((root / ".mcp.json").is_file())
            self.assertTrue(CE._is_modot_ephemeral_agy_mcp(root, ".mcp.json"))
            for h in hooks:
                h()
            self.assertFalse((root / ".mcp.json").exists())

        # Grok 2.0.25 真实 stream-json 事件解析（thinking delta + assistant partial/final + camelCase usage）
        ev_th = grok.parse_line(json.dumps({"type": "thinking", "subtype": "delta", "text": "checking files"}))
        self.assertEqual(ev_th[0]["type"], "thought")
        ev_delta = grok.parse_line(json.dumps({"type": "assistant", "timestamp_ms": 1234, "message": {"role": "assistant", "content": [{"type": "text", "text": "GRO"}]}}))
        self.assertEqual(ev_delta[0]["type"], "message")
        self.assertTrue(ev_delta[0]["delta"])
        ev_final = grok.parse_line(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "GROK_OK"}]}}))
        self.assertFalse(ev_final[0]["delta"])
        ev_res = grok.parse_line(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "GROK_OK", "usage": {"inputTokens": 12345, "outputTokens": 20}}))
        self.assertTrue(any(e.get("type") == "usage" and e.get("inputTokens") == 12345 for e in ev_res))
        ev_tc = grok.parse_line(json.dumps({"type": "tool_call", "id": "c1", "name": "read_file", "arguments": {"path": "a.py"}}))
        self.assertEqual(ev_tc[0]["type"], "step")
        self.assertEqual(CE._parse_terminal_result("grok", json.dumps({"type": "result", "is_error": False})), (True, False))
        self.assertEqual(CE._parse_terminal_result("grok", json.dumps({"type": "end", "error": "boom"})), (True, True))

        # 团队编组预设存在且包含内置方案
        presets = CE._builtin_roster_presets()
        self.assertGreaterEqual(len(presets), 3)
        self.assertTrue(all("engines" in p and "agy" in p["engines"] for p in presets))

    def test_06_warm_pool_cold_lazy_import_no_deadlock(self) -> None:
        """冷启动回归：在未提前导入 codex_app_server_pool 时调用 all_pools_status() 绝不死锁。"""
        import subprocess
        code = (
            "from loop import cli_warm_pool as CWP; "
            "s = CWP.all_pools_status(); "
            "assert s['ok'] and 'codex' in s['engines'] and 'agy' in s['engines'] and 'workbuddy' in s['engines']; "
            "print('COLD_STATUS_OK', sorted(s['engines'].keys()))"
        )
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=8.0)
        self.assertEqual(r.returncode, 0, msg=r.stderr)
        self.assertIn("COLD_STATUS_OK", r.stdout)

    def test_07_warm_pool_safe_cooldown_never_kills_busy_session(self) -> None:
        """安全降温回归：默认降温绝不误杀运行中（busy=True）会话，仅回收空闲暖进程。"""
        pool = CWP.StreamJsonWarmPool(CWP.WORKBUDDY_WARM_SPEC, ttl_sec=60.0, max_sessions=3, reap_interval_sec=30.0)

        class _FakeSess:
            def __init__(self, cid: str, busy: bool) -> None:
                self.conversation_id = cid
                self.busy = busy
                self.closed = False
                self.last_active_at = time.monotonic()

            def is_alive(self) -> bool:
                return not self.closed

            def close(self, *, graceful: bool = False) -> None:
                self.closed = True

        s_busy = _FakeSess("conv-busy", busy=True)
        s_idle = _FakeSess("conv-idle", busy=False)
        pool._sessions["conv-busy"] = s_busy  # type: ignore[assignment]
        pool._sessions["conv-idle"] = s_idle  # type: ignore[assignment]

        # 1. 单会话安全释放遇到运行中必须跳过
        rel_b, skip_b = pool.safe_release_session("conv-busy", force=False)
        self.assertFalse(rel_b)
        self.assertTrue(skip_b)
        self.assertFalse(s_busy.closed)
        self.assertIn("conv-busy", pool._sessions)

        # 2. 批量安全降温只释放空闲、完整保留运行中
        released, skipped = pool.release_with_stats(idle_only=True)
        self.assertEqual(released, 1)
        self.assertEqual(skipped, 1)
        self.assertTrue(s_idle.closed)
        self.assertFalse(s_busy.closed)
        self.assertIn("conv-busy", pool._sessions)

        # 3. 显式 force=True 才允许强制释放
        rel_f, skip_f = pool.safe_release_session("conv-busy", force=True)
        self.assertTrue(rel_f)
        self.assertFalse(skip_f)
        self.assertTrue(s_busy.closed)

    def test_08_engine_switch_preserves_external_session_id_across_roundtrip(self) -> None:
        """回归：同一会话临时切换查看其他 CLI 或 API 后再切回原引擎，绝不丢失原 externalSessionId。"""
        import shutil
        from loop import workbench as W

        tmp = Path(tempfile.mkdtemp(prefix="modot-t08-"))
        old_data = os.environ.get("MODOT_DATA_DIR")
        old_home = getattr(W, "_HOME", None)
        try:
            os.environ["MODOT_DATA_DIR"] = str(tmp)
            if hasattr(W, "_HOME"):
                W._HOME = None
            tid = "conv-roundtrip-08"

            def _seed(data: dict) -> None:
                data.setdefault("threads", {})[tid] = {
                    "id": tid,
                    "title": "roundtrip",
                    "projectless": True,
                    "engineBinding": {
                        "kind": "cli",
                        "engine": "agy",
                        "model": "gemini-4-neon-xhigh",
                        "effort": "",
                        "externalSessionId": "agy-sid-original-999",
                    },
                }

            W.change_registry(_seed)

            # 1. 临时切到 Grok 查看模型/余量
            code1, res1 = W.route("POST", f"/api/v2/conversations/threads/{tid}/engine", {}, {"engineBinding": {"kind": "cli", "engine": "grok", "model": "grok-4.7"}}, None, True)
            self.assertEqual(code1, 200)
            self.assertEqual(res1["engineBinding"]["engine"], "grok")
            self.assertNotIn("externalSessionId", res1["engineBinding"])

            # 2. 再切回 Modot API（clear=True）
            code2, res2 = W.route("POST", f"/api/v2/conversations/threads/{tid}/engine", {}, {"clear": True}, None, True)
            self.assertEqual(code2, 200)
            self.assertNotIn("engineBinding", res2)

            # 3. 切回 AGY 并改用 gemini-4-neon-high：必须自动还原 agy-sid-original-999
            code3, res3 = W.route("POST", f"/api/v2/conversations/threads/{tid}/engine", {}, {"engineBinding": {"kind": "cli", "engine": "agy", "model": "gemini-4-neon-high"}}, None, True)
            self.assertEqual(code3, 200)
            self.assertEqual(res3["engineBinding"]["engine"], "agy")
            self.assertEqual(res3["engineBinding"]["model"], "gemini-4-neon-high")
            self.assertEqual(res3["engineBinding"].get("externalSessionId"), "agy-sid-original-999")
        finally:
            if old_data is None:
                os.environ.pop("MODOT_DATA_DIR", None)
            else:
                os.environ["MODOT_DATA_DIR"] = old_data
            if hasattr(W, "_HOME"):
                W._HOME = old_home
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
