#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""12 家内置 CLI 引擎（原 4 家 + 一/二梯队 8 家）与按模型动态推理强度规则回归测试。"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cli_engines as CE
from loop import cli_warm_pool as CWP


class CliHub12EnginesAndEffortsTests(unittest.TestCase):
    def test_01_all_12_engines_registered_and_aliases_resolve(self) -> None:
        expected = (
            "codex", "agy", "workbuddy", "grok",
            "claude", "cursor", "gemini", "copilot",
            "kimi", "qwen", "opencode", "qoder",
        )
        self.assertEqual(CE.ENGINE_IDS, expected)
        for eid in expected:
            self.assertIn(eid, CE._ENGINE_META)
            self.assertIn(eid, CE._EFFORT_OPTIONS)
            self.assertIn(eid, CE._DEFAULT_MODELS)
            adapter = CE.get_adapter(eid)
            self.assertEqual(adapter.engine_id, eid)

        for alias, target in [
            ("claude-code", "claude"),
            ("cursor-agent", "cursor"),
            ("gemini-cli", "gemini"),
            ("github-copilot", "copilot"),
            ("kimi-code", "kimi"),
            ("qwen-code", "qwen"),
            ("qodercli", "qoder"),
            ("iflow", "qoder"),
        ]:
            resolved = CE.resolve_engine_choice(alias, "m1", "high")
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved["kind"], "cli")
            self.assertEqual(resolved["engine"], target)

    def test_02_effort_overlay_never_forces_low_on_empty_default(self) -> None:
        for eid in ("grok", "codex", "workbuddy", "claude", "gemini", "copilot", "kimi", "qwen", "opencode"):
            row = {
                "id": eid,
                "models": list(CE._DEFAULT_MODELS[eid]),
            }
            out = CE._apply_cfg_overlay(row, {"defaultModel": "", "defaultEffort": ""}, eid)
            self.assertEqual(out["defaultEffort"], "", msg=f"{eid} should preserve empty follow-default effort")
            self.assertEqual(out["efforts"], CE._EFFORT_OPTIONS[eid])

    def test_03_codex_per_model_efforts_and_high_tiers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-codex-eff-") as td:
            fake_home = Path(td)
            cdir = fake_home / ".codex"
            cdir.mkdir()
            (cdir / "config.toml").write_text(
                'model = "gpt-6.3-astra"\nmodel_reasoning_effort = "medium"\n',
                encoding="utf-8",
            )
            (cdir / "models_cache.json").write_text(json.dumps({
                "models": [
                    {
                        "slug": "gpt-6.3-astra",
                        "display_name": "GPT-6.3-Astra",
                        "visibility": "list",
                        "default_reasoning_level": "low",
                        "supported_reasoning_levels": [
                            {"effort": "low", "description": "Fast"},
                            {"effort": "medium", "description": "Balanced"},
                            {"effort": "high", "description": "Deep"},
                            {"effort": "xhigh", "description": "Extra high"},
                            {"effort": "max", "description": "Maximum"},
                            {"effort": "ultra", "description": "Ultra delegation"},
                            {"effort": "persistent", "description": "Long-running"},
                        ],
                    },
                    {
                        "slug": "gpt-6-luna",
                        "display_name": "GPT-6-Luna",
                        "visibility": "list",
                        "default_reasoning_level": "medium",
                        "supported_reasoning_levels": [
                            {"effort": "low", "description": "Fast"},
                            {"effort": "medium", "description": "Balanced"},
                            {"effort": "high", "description": "Deep"},
                            {"effort": "xhigh", "description": "Extra high"},
                            {"effort": "max", "description": "Maximum"},
                        ],
                    },
                ]
            }), encoding="utf-8")

            codex = CE.get_adapter("codex")
            with mock.patch.object(Path, "home", return_value=fake_home):
                models = codex.list_models("codex.exe")
            m_def = next(m for m in models if m["id"] == "")
            m_63 = next(m for m in models if m["id"] == "gpt-6.3-astra")
            m_luna = next(m for m in models if m["id"] == "gpt-6-luna")
            self.assertEqual(m_def["defaultEffort"], "medium")
            self.assertEqual(m_63["efforts"], ["low", "medium", "high", "xhigh", "max", "ultra", "persistent"])
            self.assertEqual(m_63["defaultEffort"], "low")
            self.assertEqual(m_luna["efforts"], ["low", "medium", "high", "xhigh", "max"])
            self.assertNotIn("ultra", m_luna["efforts"])

            for ef in ("max", "ultra", "persistent"):
                argv, _ = codex.build_command("codex.exe", prompt="hi", cwd=td, model="gpt-6.3-astra", effort=ef)
                self.assertIn(f'model_reasoning_effort="{ef}"', argv)

    def test_04_agy_sibling_tiers_and_none_effort_guard(self) -> None:
        raw = "\n".join([
            "  gemini-4-neon-low\tGemini Neon (Low)",
            "  gemini-4-neon-medium\tGemini Neon (Medium)",
            "  gemini-4-neon-high\tGemini Neon (High)",
            "  gemini-4-neon-xhigh\tGemini Neon (XHigh)",
            "  gemini-4-carbon-low\tGemini Carbon (Low)",
            "  gemini-4-carbon-high\tGemini Carbon (High)",
            "  gemini-pro-orchestrator-neon\tOrchestrator (Neon)",
        ])
        parsed = CE._parse_agy_models_output(raw)
        neon_h = next(m for m in parsed if m["id"] == "gemini-4-neon-high")
        carb_h = next(m for m in parsed if m["id"] == "gemini-4-carbon-high")
        orch = next(m for m in parsed if m["id"] == "gemini-pro-orchestrator-neon")

        self.assertTrue(neon_h["effortEmbedded"])
        self.assertEqual(neon_h["embeddedEffort"], "high")
        self.assertEqual(neon_h["efforts"], ["low", "medium", "high", "xhigh"])
        self.assertEqual(neon_h["effortTierMap"]["xhigh"], "gemini-4-neon-xhigh")
        self.assertEqual(carb_h["efforts"], ["low", "high"])
        self.assertEqual(orch["efforts"], [])

        agy = CE.get_adapter("agy")
        argv_suffixed, _ = agy.build_command("agy.exe", prompt="hi", cwd=".", model="gemini-4-neon-high", effort="low")
        self.assertNotIn("--effort", argv_suffixed)
        argv_unsuffixed, _ = agy.build_command("agy.exe", prompt="hi", cwd=".", model="gemini-4-neon", effort="none")
        self.assertIn("--effort", argv_unsuffixed)
        self.assertIn("none", argv_unsuffixed)

    def test_05_workbuddy_minimal_effort_and_help_models(self) -> None:
        self.assertIn("minimal", CE._EFFORT_OPTIONS["workbuddy"])
        wb = CE.get_adapter("workbuddy")
        argv, stdin_txt = wb.build_command("codebuddy.cmd", prompt="hi", cwd=".", model="glm-5.4", effort="minimal")
        self.assertEqual(stdin_txt, "hi")
        self.assertIn("--effort", argv)
        self.assertIn("minimal", argv)

        fake_help = "  --model <model>  Currently supported: (hy4std, glm-5.4, deepseek-v4-pro)"
        with mock.patch("loop.engines.workbuddy._run_quick_cmd", return_value=(0, fake_help, "")):
            models = wb.list_models("codebuddy.cmd")
        ids = {m["id"] for m in models}
        self.assertTrue({"hy4std", "glm-5.4", "deepseek-v4-pro"}.issubset(ids))

        # CodeBuddy CLI has no `auth status` subcommand; check_auth_status must NOT invoke any subprocess/LLM call.
        self.assertIn("CodeBuddy", CE._ENGINE_META["workbuddy"]["name"])
        with mock.patch("loop.engines.workbuddy._run_quick_cmd", side_effect=AssertionError("must not call codebuddy auth status")):
            self.assertIsNone(wb.check_auth_status("codebuddy.cmd"))

    def test_06_tier1_claude_cursor_gemini_copilot_adapters(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-tier1-") as td:
            root = Path(td)
            mcp_cmd = [sys.executable, "-m", "loop.modot_mcp_server"]
            mcp_env = {"MODOT_MCP_TOKEN": "tok_test"}

            # 1. Claude Code + warm pool
            claude = CE.get_adapter("claude")
            tfiles: list[Path] = []
            argv, stdin_txt = claude.build_command(
                "claude.exe", prompt="fix bug", cwd=td, model="claude-opus-5-6", effort="xhigh",
                permission_mode="auto", resume_session_id="cs-1",
                mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, temp_files=tfiles,
            )
            self.assertEqual(stdin_txt, "fix bug")
            self.assertIn("--effort", argv)
            self.assertIn("xhigh", argv)
            self.assertIn("--strict-mcp-config", argv)
            self.assertIn("--resume", argv)
            self.assertEqual(len(tfiles), 1)
            for tf in tfiles:
                tf.unlink(missing_ok=True)
            ev_c = claude.parse_line(json.dumps({
                "type": "stream_event",
                "session_id": "cs-1",
                "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "plan"}},
            }))
            self.assertTrue(any(e["type"] == "thought" and e["text"] == "plan" for e in ev_c))
            self.assertIn("claude", CWP.all_pools_status()["engines"])

            # 2. Cursor CLI
            cursor = CE.get_adapter("cursor")
            hooks: list = []
            argv_cur, stdin_cur = cursor.build_command(
                "agent.exe", prompt="inspect", cwd=td, model="composer-2.5",
                permission_mode="auto", resume_session_id="cur-9",
                mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, cleanup_hooks=hooks,
            )
            self.assertEqual(stdin_cur, "inspect")
            self.assertIn("--trust", argv_cur)
            self.assertIn("--force", argv_cur)
            self.assertIn("--approve-mcps", argv_cur)
            self.assertIn("--resume=cur-9", argv_cur)
            self.assertTrue((root / ".cursor" / "mcp.json").is_file())
            self.assertTrue(CE._is_modot_ephemeral_agy_mcp(root, ".cursor/mcp.json"))
            for h in hooks:
                h()
            self.assertFalse((root / ".cursor" / "mcp.json").exists())

            # 3. Gemini CLI (with ephemeral thinkingLevel + MCP overlay)
            gemini = CE.get_adapter("gemini")
            hooks_g: list = []
            argv_g, stdin_g = gemini.build_command(
                "gemini.cmd", prompt="check", cwd=td, model="gemini-3.8-flash", effort="minimal",
                permission_mode="full", mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, cleanup_hooks=hooks_g,
            )
            self.assertEqual(stdin_g, "check")
            self.assertIn("--approval-mode", argv_g)
            self.assertIn("yolo", argv_g)
            g_cfg = json.loads((root / ".gemini" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(
                g_cfg["modelConfigs"]["customAliases"]["gemini-3.8-flash"]["modelConfig"]["generateContentConfig"]["thinkingConfig"]["thinkingLevel"],
                "minimal",
            )
            self.assertTrue(CE._is_modot_ephemeral_agy_mcp(root, ".gemini/settings.json"))
            for h in hooks_g:
                h()
            self.assertFalse((root / ".gemini" / "settings.json").exists())

            # 4. GitHub Copilot CLI
            copilot = CE.get_adapter("copilot")
            tf_cp: list[Path] = []
            argv_cp, stdin_cp = copilot.build_command(
                "copilot.exe", prompt="audit", cwd=td, model="gpt-6.1-sol", effort="max",
                permission_mode="full", resume_session_id="cp-7",
                mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, temp_files=tf_cp,
            )
            self.assertIsNone(stdin_cp)
            self.assertIn("--reasoning-effort", argv_cp)
            self.assertIn("max", argv_cp)
            self.assertIn("--allow-all", argv_cp)
            self.assertIn("--additional-mcp-config", argv_cp)
            self.assertIn("--resume=cp-7", argv_cp)
            for tf in tf_cp:
                tf.unlink(missing_ok=True)
            ev_cp = copilot.parse_line(json.dumps({
                "type": "assistant.message_delta",
                "sessionId": "cp-7",
                "data": {"deltaContent": "hello"},
            }))
            self.assertTrue(any(e["type"] == "message" and e["text"] == "hello" for e in ev_cp))
            self.assertEqual(CE._parse_terminal_result("copilot", json.dumps({"type": "session.idle"})), (True, False))

    def test_07_tier2_kimi_qwen_opencode_qoder_adapters(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-tier2-") as td:
            root = Path(td)
            mcp_cmd = [sys.executable, "-m", "loop.modot_mcp_server"]
            mcp_env = {"MODOT_MCP_TOKEN": "tok_t2"}

            # 1. Kimi Code CLI (off -> --no-thinking; high -> --thinking + env)
            kimi = CE.get_adapter("kimi")
            argv_k_off, _ = kimi.build_command("kimi.exe", prompt="hi", cwd=td, effort="off")
            self.assertIn("--no-thinking", argv_k_off)
            self.assertEqual(kimi.turn_env(effort="off"), {})
            tf_k: list[Path] = []
            argv_k_hi, stdin_k = kimi.build_command(
                "kimi.exe", prompt="solve", cwd=td, model="kimi-code/k3.1-pro", effort="high",
                permission_mode="auto", resume_session_id="ks-1",
                mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, temp_files=tf_k,
            )
            self.assertEqual(stdin_k, "solve")
            self.assertIn("--thinking", argv_k_hi)
            self.assertIn("--yolo", argv_k_hi)
            self.assertIn("--mcp-config-file", argv_k_hi)
            self.assertIn("--session", argv_k_hi)
            self.assertEqual(kimi.turn_env(effort="high"), {"KIMI_MODEL_THINKING_EFFORT": "high"})
            for tf in tf_k:
                tf.unlink(missing_ok=True)

            # 2. Qwen Code CLI (.qwen/settings.json ephemeral MCP + reasoningEffort)
            qwen = CE.get_adapter("qwen")
            hooks_q: list = []
            argv_q, stdin_q = qwen.build_command(
                "qwen.cmd", prompt="refactor", cwd=td, model="qwen4-max", effort="xhigh",
                permission_mode="auto", mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, cleanup_hooks=hooks_q,
            )
            self.assertEqual(stdin_q, "refactor")
            self.assertIn("--approval-mode", argv_q)
            self.assertIn("auto", argv_q)
            q_cfg = json.loads((root / ".qwen" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(q_cfg["model"]["reasoningEffort"], "xhigh")
            self.assertTrue(CE._is_modot_ephemeral_agy_mcp(root, ".qwen/settings.json"))
            for h in hooks_q:
                h()
            self.assertFalse((root / ".qwen" / "settings.json").exists())

            # 3. OpenCode CLI (--variant + OPENCODE_CONFIG_CONTENT zero-pollution MCP)
            oc = CE.get_adapter("opencode")
            argv_oc, stdin_oc = oc.build_command(
                "opencode.exe", prompt="explain", cwd=td, model="openai/gpt-6.1-sol", effort="max",
                resume_session_id="ses_1",
            )
            self.assertIsNone(stdin_oc)
            self.assertIn("run", argv_oc)
            self.assertIn("--variant", argv_oc)
            self.assertIn("max", argv_oc)
            self.assertIn("--session", argv_oc)
            oc_env = oc.turn_env(permission_mode="readonly", mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env)
            oc_cfg = json.loads(oc_env["OPENCODE_CONFIG_CONTENT"])
            self.assertEqual(oc_cfg["permission"]["edit"], "deny")
            self.assertEqual(oc_cfg["mcp"]["modot"]["type"], "local")
            ev_oc = oc.parse_line(json.dumps({"type": "text", "sessionID": "ses_1", "part": {"text": "ok"}}))
            self.assertTrue(any(e["type"] == "message" and e["text"] == "ok" for e in ev_oc))

            # 4. Qoder CLI (Alibaba / successor to iFlow)
            qoder = CE.get_adapter("qoder")
            hooks_qd: list = []
            argv_qd, stdin_qd = qoder.build_command(
                "qodercli.exe", prompt="plan", cwd=td, model="ultimate",
                permission_mode="auto", resume_session_id="qd-1",
                mcp_bridge_cmd=mcp_cmd, mcp_bridge_env=mcp_env, cleanup_hooks=hooks_qd,
            )
            self.assertEqual(stdin_qd, "plan")
            self.assertIn("--model", argv_qd)
            self.assertIn("ultimate", argv_qd)
            self.assertIn("--yolo", argv_qd)
            self.assertTrue((root / ".mcp.json").is_file())
            for h in hooks_qd:
                h()
            self.assertFalse((root / ".mcp.json").exists())


if __name__ == "__main__":
    unittest.main()
