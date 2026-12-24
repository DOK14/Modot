#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot CLI Hub macOS / POSIX 引擎适配、进程生命周期与桌面底座整合单测。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import cli_engines as CE
from loop import cli_warm_pool as WP
from loop.desktop_cu import visual_grid as VG
from loop.desktop_cu import wait_monitor as WM
from loop.engines import codex as CODEX
from loop.engines import common as COMMON
from loop.engines import workbuddy as WB
from loop.engines import workspace_diff as WD


class TestCliHubMacosEngines(unittest.TestCase):
    def test_parse_ps_cputime_sec_formats(self) -> None:
        self.assertAlmostEqual(CE._parse_ps_cputime_sec("0:01.23") or 0.0, 1.23, places=3)
        self.assertAlmostEqual(CE._parse_ps_cputime_sec("12:34.56") or 0.0, 12 * 60 + 34.56, places=3)
        self.assertAlmostEqual(CE._parse_ps_cputime_sec("00:05:10") or 0.0, 310.0, places=3)
        self.assertAlmostEqual(CE._parse_ps_cputime_sec("2-03:04:05") or 0.0, 2 * 86400 + 3 * 3600 + 4 * 60 + 5, places=3)
        self.assertAlmostEqual(CE._parse_ps_cputime_sec("1-00:00:00.50") or 0.0, 86400.5, places=3)
        self.assertIsNone(CE._parse_ps_cputime_sec(""))
        self.assertIsNone(CE._parse_ps_cputime_sec("not-a-time"))
        self.assertIsNone(CE._parse_ps_cputime_sec("-1:00"))

    def test_current_process_cpu_and_ram_sampling(self) -> None:
        cpu = CE._sample_process_tree_cpu_sec(os.getpid())
        self.assertIsNotNone(cpu)
        self.assertGreaterEqual(float(cpu or 0.0), 0.0)
        ram = WP.process_ram_mb(os.getpid())
        self.assertGreater(ram, 0.0)

    @unittest.skipIf(COMMON.IS_WINDOWS, "POSIX process-group kill test")
    def test_posix_kill_process_tree_terminates_grandchild(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            pid_file = Path(td) / "grandchild.pid"
            child_code = (
                "import pathlib, subprocess, sys, time\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(gc.pid), encoding='ascii')\n"
                "time.sleep(60)\n"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 5.0
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(pid_file.exists(), "grandchild pid file was not written")
                gc_pid = int(pid_file.read_text(encoding="ascii").strip())
                # Verify process tree CPU sampler sees live process tree
                cpu = CE._sample_process_tree_cpu_sec(proc.pid)
                self.assertIsNotNone(cpu)
                WD._kill_process_tree(proc)
                # Both root and grandchild must be gone shortly after killpg
                end_wait = time.monotonic() + 3.0
                still_alive = True
                while time.monotonic() < end_wait:
                    try:
                        os.kill(gc_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        still_alive = False
                        break
                    except PermissionError:
                        still_alive = False
                        break
                self.assertFalse(still_alive, f"grandchild {gc_pid} survived _kill_process_tree")
            finally:
                if proc.poll() is None:
                    WD._kill_process_tree(proc)

    def test_macos_auth_command_script_quoting_and_cleanup(self) -> None:
        script = CE._build_macos_auth_command_script(
            ["/Applications/CodeBuddy IDE.app/Contents/Resources/codebuddy", "login", "--mode", "browser"],
            env_path="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        )
        self.assertIn("#!/bin/bash", script)
        self.assertIn("unset ELECTRON_RUN_AS_NODE", script)
        self.assertIn("trap 'rm -f \"$SELF\" 2>/dev/null || true' EXIT", script)
        self.assertIn("export PATH=/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin", script)
        self.assertIn("'/Applications/CodeBuddy IDE.app/Contents/Resources/codebuddy' login --mode browser", script)

    def test_runtime_preamble_platform_desktop_label(self) -> None:
        with mock.patch.object(CE, "IS_MACOS", True):
            txt_mac = CE.build_runtime_context_preamble("codex", "conv_mac")
        self.assertIn("macOS 桌面操控（Computer Use）", txt_mac)
        self.assertNotIn("Windows 桌面操控", txt_mac)

        with mock.patch.object(CE, "IS_MACOS", False):
            txt_win = CE.build_runtime_context_preamble("codex", "conv_win")
        self.assertIn("Windows 桌面操控（Computer Use）", txt_win)

    def test_ensure_subprocess_env_strips_electron_node_and_prepends_exe_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_exe = Path(td) / "bin" / "codex"
            fake_exe.parent.mkdir(parents=True, exist_ok=True)
            fake_exe.write_text("#!/bin/sh\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"ELECTRON_RUN_AS_NODE": "1", "PATH": "/usr/bin:/bin"}, clear=False):
                env = COMMON.ensure_subprocess_env(str(fake_exe))
            self.assertNotIn("ELECTRON_RUN_AS_NODE", env)
            first_seg = env["PATH"].split(os.pathsep)[0]
            self.assertEqual(os.path.normpath(first_seg), os.path.normpath(str(fake_exe.parent)))

    def test_posix_zshrc_path_management_add_idempotent_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            zshrc = home / ".zshrc"
            zshrc.write_text("# existing user config\nexport EDITOR=vim\n", encoding="utf-8")
            bin_dir = home / ".local" / "bin"
            bin_dir.mkdir(parents=True)

            with (
                mock.patch.object(COMMON, "IS_WINDOWS", False),
                mock.patch.object(COMMON, "IS_MACOS", True),
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.dict(os.environ, {"SHELL": "/bin/zsh", "PATH": "/usr/bin:/bin"}, clear=False),
            ):
                r1 = COMMON.configure_user_path(str(bin_dir), action="add")
                self.assertTrue(r1["ok"])
                self.assertFalse(r1["alreadyPresent"])
                self.assertTrue(r1["inUserPath"])
                content1 = zshrc.read_text(encoding="utf-8")
                self.assertIn("# existing user config", content1)
                self.assertIn("# >>> Modot CLI Hub PATH >>>", content1)
                self.assertIn(str(bin_dir), content1)
                self.assertIn(str(bin_dir), COMMON.read_user_path())

                # Second add is idempotent
                r2 = COMMON.configure_user_path(str(bin_dir), action="add")
                self.assertTrue(r2["ok"])
                self.assertTrue(r2["alreadyPresent"])
                self.assertEqual(zshrc.read_text(encoding="utf-8").count("# >>> Modot CLI Hub PATH >>>"), 1)

                # Remove cleans managed block and keeps user content
                r3 = COMMON.configure_user_path(str(bin_dir), action="remove")
                self.assertTrue(r3["ok"])
                self.assertFalse(r3["inUserPath"])
                content3 = zshrc.read_text(encoding="utf-8")
                self.assertIn("export EDITOR=vim", content3)
                self.assertNotIn("# >>> Modot CLI Hub PATH >>>", content3)

    @unittest.skipIf(COMMON.IS_WINDOWS, "POSIX symlink and executable bit test")
    def test_posix_detect_executable_preserves_symlink_and_checks_xok(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            real_target = root / "lib" / "node_modules" / "@openai" / "codex" / "bin" / "codex"
            real_target.parent.mkdir(parents=True)
            real_target.write_text("#!/bin/sh\necho 1\n", encoding="utf-8")
            os.chmod(real_target, 0o755)

            brew_bin = root / "homebrew" / "bin"
            brew_bin.mkdir(parents=True)
            symlink_exe = brew_bin / "codex"
            os.symlink(real_target, symlink_exe)

            non_exec = brew_bin / "not-exec-codex"
            non_exec.write_text("plain file\n", encoding="utf-8")
            os.chmod(non_exec, 0o644)

            # Non-executable configured path must be ignored
            with (
                mock.patch.object(COMMON, "_which_posix", return_value=None),
                mock.patch.object(COMMON, "_posix_extra_bin_dirs", return_value=[]),
                mock.patch.object(Path, "home", return_value=root / "empty_home"),
            ):
                found_bad, _ = COMMON.detect_executable("codex", configured_path=str(non_exec))
                self.assertEqual(found_bad, "")

                # Executable symlink preserves lexical homebrew/bin path instead of resolving into node_modules
                found_ok, in_path = COMMON.detect_executable("codex", configured_path=str(symlink_exe))
                self.assertEqual(found_ok, os.path.abspath(str(symlink_exe)))
                self.assertIsInstance(in_path, bool)

                # probe_engine() must also keep lexical symlink directory as executableDir (not node_modules/.../bin)
                with (
                    mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "codex-cli 0.179.0\n", "")),
                    mock.patch.object(CE, "load_config", return_value={"engines": {"codex": {"executablePath": str(symlink_exe)}}}),
                ):
                    probed = CE.probe_engine("codex", force=True)
                self.assertEqual(probed["executablePath"], os.path.abspath(str(symlink_exe)))
                self.assertEqual(probed["executableDir"], os.path.abspath(str(brew_bin)))
                self.assertNotIn("node_modules", probed["executableDir"])

    def test_candidate_executables_macos_includes_codex_and_workbuddy_locations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wb_node_bin = home / ".workbuddy" / "binaries" / "node" / "versions" / "v22.14.0" / "bin"
            wb_node_bin.mkdir(parents=True)
            (wb_node_bin / "codebuddy").write_text("#!/bin/sh\n", encoding="utf-8")
            if not COMMON.IS_WINDOWS:
                os.chmod(wb_node_bin / "codebuddy", 0o755)

            with (
                mock.patch.object(COMMON, "IS_WINDOWS", False),
                mock.patch.object(COMMON, "IS_MACOS", True),
                mock.patch.object(Path, "home", return_value=home),
                mock.patch.object(COMMON, "_posix_extra_bin_dirs", return_value=["/opt/homebrew/bin", str(wb_node_bin)]),
                mock.patch.object(COMMON, "_posix_effective_path", return_value="/opt/homebrew/bin:/usr/bin:/bin"),
            ):
                codex_cands = [str(p).replace("\\", "/") for p in COMMON._candidate_executables("codex")]
                wb_cands = [str(p).replace("\\", "/") for p in COMMON._candidate_executables("workbuddy")]
                self.assertTrue(any(p.endswith("codex") and "homebrew" in p for p in codex_cands))
                self.assertTrue(any("Codex.app" in p for p in codex_cands))
                self.assertTrue(any(p.endswith("codebuddy") and ".workbuddy" in p for p in wb_cands))
                self.assertTrue(any("WorkBuddy.app" in p for p in wb_cands))

    def test_codex_home_override_and_sqlite_path_with_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td) / "My Codex Home With Spaces"
            codex_home.mkdir(parents=True)
            db = codex_home / "state_5.sqlite"
            conn = sqlite3.connect(str(db))
            try:
                conn.execute(
                    "CREATE TABLE threads (id TEXT, title TEXT, cwd TEXT, updated_at INTEGER, "
                    "created_at INTEGER, rollout_path TEXT, archived INTEGER, first_user_message TEXT)"
                )
                conn.execute(
                    "INSERT INTO threads VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    ("th-mac-001", "macOS Codex Thread", str(codex_home), 1760000000, 1760000000, "", 0, "hello"),
                )
                conn.commit()
            finally:
                conn.close()

            with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
                adapter = CODEX.CodexAdapter()
                items = adapter.list_local_sessions(limit=5)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["id"], "th-mac-001")
            self.assertEqual(items[0]["title"], "macOS Codex Thread")

    def test_workbuddy_models_and_local_sessions_from_both_homes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            wb_dir = home / ".workbuddy"
            cb_proj = home / ".codebuddy" / "projects" / "demo-proj"
            wb_dir.mkdir(parents=True)
            cb_proj.mkdir(parents=True)
            (wb_dir / "models.json").write_text(
                json.dumps({"models": [{"id": "glm-5-turbo", "name": "GLM-5 Turbo", "contextWindow": 200000}]}),
                encoding="utf-8",
            )
            sess_file = cb_proj / "wb-sess-001.jsonl"
            sess_file.write_text(
                "\n".join([
                    json.dumps({"session_id": "wb-sess-001", "cwd": str(home), "type": "user",
                                "message": {"role": "user", "content": "帮我检查 macOS 打包脚本"}}),
                    json.dumps({"session_id": "wb-sess-001", "type": "assistant",
                                "message": {"role": "assistant", "content": [{"type": "text", "text": "已完成检查。"}]}}),
                ]) + "\n",
                encoding="utf-8",
            )

            with mock.patch.object(Path, "home", return_value=home):
                adapter = WB.WorkBuddyAdapter()
                models = adapter.list_models("")
                self.assertTrue(any(m["id"] == "glm-5-turbo" for m in models))
                cw, src = adapter.resolve_context_window("glm-5-turbo")
                self.assertEqual(cw, 200000)
                self.assertEqual(src, "models_cache")

                sessions = adapter.list_local_sessions(limit=10)
                self.assertEqual(len(sessions), 1)
                self.assertEqual(sessions[0]["id"], "wb-sess-001")
                self.assertIn("macOS 打包脚本", sessions[0]["title"])

                preview = adapter.read_local_session_preview("wb-sess-001", limit=10)
                self.assertTrue(preview["ok"])
                self.assertEqual(len(preview["messages"]), 2)
                self.assertEqual(preview["messages"][1]["role"], "assistant")

    def test_workbuddy_check_auth_status_parsing(self) -> None:
        adapter = WB.WorkBuddyAdapter()
        with mock.patch.object(
            CE,
            "_run_quick_cmd",
            return_value=(1, "", "Authentication required. Please use /login command to sign in to your account"),
        ):
            st = adapter.check_auth_status("/usr/local/bin/codebuddy")
        self.assertIsNotNone(st)
        self.assertFalse(st["authenticated"])
        self.assertEqual(st["source"], "codebuddy_auth_status")

        with mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "Logged in as dev@example.com\n", "")):
            st_ok = adapter.check_auth_status("/usr/local/bin/codebuddy")
        self.assertIsNotNone(st_ok)
        self.assertTrue(st_ok["authenticated"])
        self.assertIn("dev@example.com", st_ok["detail"])

        with mock.patch.object(CE, "_run_quick_cmd", return_value=(1, "", "error: unknown command 'auth'")):
            self.assertIsNone(adapter.check_auth_status("/usr/local/bin/codebuddy"))

    def test_mcp_server_strips_nested_images_and_compacts_large_png(self) -> None:
        import base64
        import io
        from PIL import Image
        from loop import modot_mcp_server as MCP

        # Construct a noisy 1400x900 RGBA PNG (>150KB) to verify compaction and nested stripping
        raw_pixels = os.urandom(1400 * 900 * 4)
        big_im = Image.frombytes("RGBA", (1400, 900), raw_pixels)
        buf = io.BytesIO()
        big_im.save(buf, format="PNG")
        big_png_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        self.assertGreater(len(big_png_b64), 100_000)

        payload = {
            "ok": True,
            "targetId": "mac:1:2",
            "image": {"name": "win.png", "width": 1400, "height": 900, "data_url": f"data:image/png;base64,{big_png_b64}"},
            "diffImage": {"data_url": f"data:image/png;base64,{big_png_b64}"},
        }
        srv = MCP.ModotMcpServer(groups=["desktop"], call_handler=lambda name, args: payload)
        resp = srv.handle_message({
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "desktop_observe", "arguments": {"target_id": "mac:1:2"}},
        })
        self.assertIsNotNone(resp)
        content = resp["result"]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertNotIn("data:image/png;base64,", content[0]["text"])
        text_obj = json.loads(content[0]["text"])
        self.assertTrue(text_obj["image"].get("mcpCompacted"))
        # Image block must be JPEG and strictly compacted below the hard cap
        img_blocks = [c for c in content if c.get("type") == "image"]
        self.assertGreaterEqual(len(img_blocks), 1)
        self.assertEqual(img_blocks[0]["mimeType"], "image/jpeg")
        self.assertLessEqual(len(img_blocks[0]["data"]), MCP._DEFAULT_MCP_IMAGE_HARD_CAP_B64)

    def test_compiled_core_mcp_server_command_and_entry(self) -> None:
        import harness_core
        from loop import core_runtime

        self.assertIn("mcp-server", harness_core.ENTRIES)
        with mock.patch.dict(os.environ, {"HARNESS_COMPILED_CORE": "/opt/modot/harness-core"}, clear=False):
            self.assertEqual(core_runtime.mcp_server_command(), ["/opt/modot/harness-core", "mcp-server"])
            snips = CE.external_mcp_snippets("http://127.0.0.1:8795")
            parsed = json.loads(snips["mcpJson"])
            self.assertEqual(parsed["mcpServers"]["modot"]["command"], "/opt/modot/harness-core")
            self.assertEqual(parsed["mcpServers"]["modot"]["args"], ["mcp-server"])
        env_clean = {k: v for k, v in os.environ.items() if k != "HARNESS_COMPILED_CORE"}
        with mock.patch.dict(os.environ, env_clean, clear=True):
            cmd = core_runtime.mcp_server_command()
            self.assertEqual(cmd[-2:], ["-m", "loop.modot_mcp_server"])

    def test_desktop_cu_macos_labels_and_privacy_trim(self) -> None:
        lbl = WM._format_desktop_action_label(
            "click_text",
            target_label="5",
            delivery_mode="ax_background",
            focus_stolen=False,
        )
        self.assertIn("后台点击文字「5」", lbl)
        self.assertIn("不抢焦点", lbl)

        targets = [
            {
                "targetId": "mac:100:200",
                "backend": "mac_host_desktop",
                "appName": "Keychain Access",
                "title": "Login Keychain - alice@example.com",
                "state": "visible_background",
                "pid": 100,
                "processExe": "/System/Applications/Utilities/Keychain Access.app",
            },
            {
                "targetId": "mac:101:201",
                "backend": "mac_host_desktop",
                "appName": "Calculator",
                "title": "计算器",
                "state": "visible_background",
                "pid": 101,
                "processExe": "/System/Applications/Calculator.app",
            },
        ]
        trimmed_list, did_trim = VG._trim_empty_query_targets(targets, query="")
        self.assertTrue(did_trim)
        self.assertTrue(trimmed_list[0].get("sensitiveRedacted"))
        self.assertNotIn("pid", trimmed_list[0])
        self.assertNotIn("processExe", trimmed_list[1])


if __name__ == "__main__":
    unittest.main()
