#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modot CLI Hub 引擎、暖池、ACP 与额度秒开专项审计修复单元测试。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TIME_SCALE = max(1.0, float(os.environ.get("CI_TIME_SCALE", "1.0")))

from loop import cli_engines as CE  # noqa: E402
from loop import cli_warm_pool as CWP  # noqa: E402
from loop import codex_app_server_pool as CSP  # noqa: E402
from loop import workbench as W  # noqa: E402
from loop.engines import acp_turn as ACP  # noqa: E402
from loop.engines import agy as AGY  # noqa: E402
from loop.engines import cockpit_routes as CR  # noqa: E402
from loop.engines import cursor as CURSOR  # noqa: E402
from loop.engines import grok as GROK  # noqa: E402
from loop.engines import kimi as KIMI  # noqa: E402
from loop.engines import qoder as QODER  # noqa: E402
from loop.engines import qwen as QWEN  # noqa: E402
from loop.engines import workbuddy as WB  # noqa: E402


def _make_py_shim(root: Path, name: str, script_body: str) -> Path:
    py_file = root / f"{name}.py"
    py_file.write_text(script_body, encoding="utf-8")
    if sys.platform == "win32":
        shim = root / f"{name}.cmd"
        shim.write_text(f'@echo off\r\n"{sys.executable}" -u "{py_file}" %*\r\n', encoding="utf-8")
        return shim
    shim = root / f"{name}.sh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -u "{py_file}" "$@"\n', encoding="utf-8")
    shim.chmod(0o755)
    return shim


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return int(code.value) == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class TestQuotaSwrAndCockpit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-audit-quota-")
        self.tmp = Path(self._tmp.name)
        self.cfg_path = self.tmp / "cli_engines.json"
        self._env = mock.patch.dict(os.environ, {"HARNESS_CLI_ENGINES": str(self.cfg_path)})
        self._env.start()
        self._clear_caches()

    def tearDown(self) -> None:
        self._clear_caches()
        self._env.stop()
        self._tmp.cleanup()

    def _clear_caches(self) -> None:
        with CE._PROBE_CACHE_LOCK:
            CE._PROBE_CACHE.clear()
        with CE._QUOTA_CACHE_LOCK:
            CE._QUOTA_CACHE.clear()
        with CE._BG_REFRESH_LOCK:
            CE._PROBE_REFRESHING.clear()
            CE._QUOTA_REFRESHING.clear()
            CE._PROBE_REFRESH_FAIL_AT.clear()
            CE._QUOTA_REFRESH_FAIL_AT.clear()

    def test_01_quota_swr_instant_return_and_deduped_bg_refresh(self) -> None:
        stale_quota = {"available": True, "source": "fake", "groups": [{"name": "old"}]}
        fresh_quota = {"available": True, "source": "fake", "groups": [{"name": "new"}]}
        calls = 0
        calls_lock = threading.Lock()
        active = 0
        max_active = 0
        bg_started = threading.Event()
        bg_release = threading.Event()

        class _SlowQuotaAdapter(CE.CliEngineAdapter):
            engine_id = "grok"

            def query_quota(self, exe_path: str):
                nonlocal calls, active, max_active
                with calls_lock:
                    calls += 1
                    active += 1
                    max_active = max(max_active, active)
                bg_started.set()
                bg_release.wait(timeout=3.0)
                with calls_lock:
                    active -= 1
                return dict(fresh_quota)

        with CE._QUOTA_CACHE_LOCK:
            CE._QUOTA_CACHE["grok"] = (time.monotonic() - (CE._QUOTA_TTL_SEC + 60.0), dict(stale_quota))

        fake_adp = _SlowQuotaAdapter()
        with mock.patch.object(CE, "detect_executable", return_value=("/usr/bin/grok", True)), \
             mock.patch.object(CE, "get_adapter", return_value=fake_adp):
            t0 = time.monotonic()
            with ThreadPoolExecutor(max_workers=5) as pool:
                results = list(pool.map(lambda _: CE.get_engine_quota("grok", force=False), range(5)))
            elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 0.35 * _TIME_SCALE, f"SWR 应毫秒返回旧快照，实际耗时 {elapsed:.3f}s")
            for r in results:
                self.assertTrue(r["ok"])
                self.assertEqual(r["engineId"], "grok")
                self.assertEqual(r["quota"]["groups"][0]["name"], "old")
                self.assertTrue(r["stale"])
                self.assertTrue(r["refreshing"])

            self.assertTrue(bg_started.wait(timeout=2.0))
            bg_release.set()
            # 等待后台刷新完成
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                with CE._BG_REFRESH_LOCK:
                    if "grok" not in CE._QUOTA_REFRESHING:
                        break
                time.sleep(0.02)

            self.assertEqual(calls, 1, "同一 eid 并发过期读取最多只能拉起 1 个后台刷新线程")
            self.assertEqual(max_active, 1)

            r_after = CE.get_engine_quota("grok", force=False)
            self.assertEqual(r_after["quota"]["groups"][0]["name"], "new")
            self.assertFalse(r_after["stale"])
            self.assertFalse(r_after["refreshing"])

    def test_02_quota_route_skips_heavy_probe_and_supports_force_refresh(self) -> None:
        n_calls = [0]

        class _StrictQuotaOnlyAdapter(CE.CliEngineAdapter):
            engine_id = "codex"

            def check_auth_status(self, exe_path: str):
                raise AssertionError("quota 接口严禁调用 check_auth_status")

            def list_models(self, exe_path: str):
                raise AssertionError("quota 接口严禁调用 list_models")

            def list_local_sessions(self, *, cwd: str = "", limit: int = 40, exe_path: str = ""):
                raise AssertionError("quota 接口严禁调用 list_local_sessions")

            def query_quota(self, exe_path: str):
                n_calls[0] += 1
                return {"available": True, "source": "codex_test", "call": n_calls[0], "groups": []}

        with mock.patch.object(CE, "detect_executable", return_value=("/usr/bin/codex", True)), \
             mock.patch.object(CE, "get_adapter", return_value=_StrictQuotaOnlyAdapter()), \
             mock.patch.object(CE, "_run_quick_cmd", side_effect=AssertionError("quota 接口严禁跑 --version")):
            code1, data1 = CR.route("GET", ["codex", "quota"], {}, {}, None)
            self.assertEqual(code1, 200)
            self.assertEqual(set(data1.keys()), {"ok", "engineId", "quota", "stale", "refreshing"})
            self.assertTrue(data1["ok"])
            self.assertEqual(data1["engineId"], "codex")
            self.assertEqual(data1["quota"]["call"], 1)
            self.assertFalse(data1["stale"])
            self.assertFalse(data1["refreshing"])

            # 命中热缓存不重查
            code2, data2 = CR.route("GET", ["codex", "quota"], {}, {}, None)
            self.assertEqual(code2, 200)
            self.assertEqual(data2["quota"]["call"], 1)

            # ?refresh=1 与 ?force=1 强制同步刷新
            code3, data3 = CR.route("GET", ["codex", "quota"], {"refresh": ["1"]}, {}, None)
            self.assertEqual(code3, 200)
            self.assertEqual(data3["quota"]["call"], 2)
            self.assertFalse(data3["stale"])
            self.assertFalse(data3["refreshing"])

            code4, data4 = CR.route("GET", ["codex", "quota"], {"force": ["1"]}, {}, None)
            self.assertEqual(code4, 200)
            self.assertEqual(data4["quota"]["call"], 3)

    def test_03_apply_cfg_overlay_preserves_quota_past_240s_and_probe_swr_single_thread(self) -> None:
        old_q = {"available": True, "source": "agy", "groups": [{"name": "stale-500s"}]}
        with CE._QUOTA_CACHE_LOCK:
            CE._QUOTA_CACHE["agy"] = (time.monotonic() - 500.0, dict(old_q))
        over = CE._apply_cfg_overlay({"id": "agy", "models": []}, {}, "agy")
        self.assertIn("quota", over, "_apply_cfg_overlay 绝不可在 240s 后硬丢已有 quota")
        self.assertEqual(over["quota"]["groups"][0]["name"], "stale-500s")

        # probe cache 过期（300s > 180s TTL, < 3600s max）：<50ms 返回旧快照并只起 1 个后台线程
        with CE._PROBE_CACHE_LOCK:
            CE._PROBE_CACHE["agy:"] = (
                time.monotonic() - 300.0,
                {
                    "id": "agy",
                    "installed": True,
                    "executablePath": "/usr/bin/agy",
                    "version": "old-ver",
                    "models": [],
                },
            )
        bg_gate = threading.Event()
        bg_hit = threading.Event()
        quota_bg_calls = [0]

        class _BgAgy(CE.CliEngineAdapter):
            engine_id = "agy"

            def check_auth_status(self, exe_path: str):
                bg_hit.set()
                bg_gate.wait(timeout=3.0)
                return {"authenticated": True, "source": "fake"}

            def list_models(self, exe_path: str):
                return []

            def query_quota(self, exe_path: str):
                quota_bg_calls[0] += 1
                return {"available": True, "source": "agy", "groups": [{"name": "refreshed"}]}

        with mock.patch.object(CE, "detect_executable", return_value=("/usr/bin/agy", True)), \
             mock.patch.object(CE, "read_user_path", return_value="/usr/bin"), \
             mock.patch.object(CE, "get_adapter", return_value=_BgAgy()), \
             mock.patch.object(CE, "_run_quick_cmd", return_value=(0, "new-ver", "")):
            t0 = time.monotonic()
            row = CE.probe_engine("agy", force=False, include_quota=True)
            dt = time.monotonic() - t0
            self.assertLess(dt, 0.35 * _TIME_SCALE)
            self.assertEqual(row["version"], "old-ver")
            self.assertEqual(row["quota"]["groups"][0]["name"], "stale-500s")
            self.assertTrue(bg_hit.wait(timeout=2.0))
            with CE._BG_REFRESH_LOCK:
                self.assertIn("agy", CE._PROBE_REFRESHING)
                self.assertNotIn("agy", CE._QUOTA_REFRESHING, "probe SWR 已携带 include_quota=True，不应同 eid 另起 quota 线程")
            bg_gate.set()
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                with CE._BG_REFRESH_LOCK:
                    if "agy" not in CE._PROBE_REFRESHING:
                        break
                time.sleep(0.02)
            self.assertEqual(quota_bg_calls[0], 1)
            row2 = CE.probe_engine("agy", force=False, include_quota=True)
            self.assertEqual(row2["version"], "new-ver")
            self.assertEqual(row2["quota"]["groups"][0]["name"], "refreshed")

    def test_04_grok_probe_skips_sessions_list_while_modal_api_still_works(self) -> None:
        cmds: list[list[str]] = []

        def _fake_cmd(argv, **kwargs):
            cmds.append(list(argv))
            if "whoami" in argv:
                return 0, json.dumps({"isAuthenticated": True, "userInfo": {"email": "u@example.com"}}), ""
            if "models" in argv:
                return 0, "Available models:\n- grok-4.7 (default)\n", ""
            if "sessions" in argv:
                return 0, "ID  TITLE  UPDATED\nsess-123456  Demo Session  2026-12-25\n", ""
            return 0, "grok 2.0.25", ""

        with mock.patch.object(CE, "detect_executable", return_value=("/usr/bin/grok", True)), \
             mock.patch.object(CE, "read_user_path", return_value="/usr/bin"), \
             mock.patch.object(CE, "_run_quick_cmd", side_effect=_fake_cmd):
            row = CE.probe_engine("grok", force=True, include_quota=False)
            self.assertTrue(row["installed"])
            self.assertFalse(any("sessions" in c for c in cmds), f"probe_engine 不应同步调用 grok sessions list: {cmds}")

            # 挂接会话弹窗按需调用 list_local_sessions 依然可用
            sessions = CE.get_adapter("grok").list_local_sessions(exe_path="/usr/bin/grok", limit=10)
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0]["id"], "sess-123456")

    def test_05_cockpit_cache_key_matches_probe_cache_key(self) -> None:
        cfg = CE.load_config()
        cfg["engines"]["codex"]["executablePath"] = "/custom/codex.exe"
        CE.save_config(cfg)
        with CE._PROBE_CACHE_LOCK:
            CE._PROBE_CACHE["codex:/custom/codex.exe"] = (
                time.monotonic(),
                {"id": "codex", "installed": True, "authStatus": {"authenticated": True}},
            )

        def _det(eid: str, configured_path: str = ""):
            if eid == "codex":
                raise AssertionError("cockpit 命中 _PROBE_CACHE['codex:/custom/codex.exe'] 时不应重复调用 detect_executable")
            return "", False

        with mock.patch.object(CE, "detect_executable", side_effect=_det), \
             mock.patch.object(CR, "_enriched_warm_pool_status", return_value={"engines": {}, "sessions": []}), \
             mock.patch.object(W, "registry", return_value={"threads": {}, "projects": {}}):
            payload = CR._build_team_cockpit_payload(None)
        cx_row = next(e for e in payload["engineOverview"] if e["id"] == "codex")
        self.assertTrue(cx_row["installed"])
        self.assertTrue(cx_row["authenticated"])

    def test_05b_swr_refresh_failure_cooldown_stops_poll_storm_and_resets_on_force_or_invalidate(self) -> None:
        # 1. Quota SWR 后台刷新返回 None / 抛异常 / available=False 时进入失败冷却，后续 force=False 返回 stale=True, refreshing=False 不再拉起子进程
        stale_q = {"available": True, "source": "grok", "groups": [{"name": "cached-ok"}]}
        mode = ["none"]
        calls = [0]

        class _FailingQuotaAdapter(CE.CliEngineAdapter):
            engine_id = "grok"

            def query_quota(self, exe_path: str):
                calls[0] += 1
                if mode[0] == "none":
                    return None
                if mode[0] == "exc":
                    raise RuntimeError("offline")
                if mode[0] == "unavail":
                    return {"available": False, "source": "grok", "note": "timeout"}
                return {"available": True, "source": "grok", "groups": [{"name": "fresh-ok"}]}

        with CE._QUOTA_CACHE_LOCK:
            CE._QUOTA_CACHE["grok"] = (time.monotonic() - (CE._QUOTA_TTL_SEC + 60.0), dict(stale_q))

        adp = _FailingQuotaAdapter()
        with mock.patch.object(CE, "detect_executable", return_value=("/usr/bin/grok", True)), \
             mock.patch.object(CE, "get_adapter", return_value=adp):
            # 第 1 次触发后台刷新（返回 None -> 进冷却）
            r1 = CE.get_engine_quota("grok", force=False)
            self.assertTrue(r1["stale"])
            self.assertTrue(r1["refreshing"])
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                with CE._BG_REFRESH_LOCK:
                    if "grok" not in CE._QUOTA_REFRESHING:
                        break
                time.sleep(0.02)
            self.assertEqual(calls[0], 1)

            # 冷却期内连续调用 force=False：均返回 stale=True, refreshing=False，绝不再拉起子进程！
            for _ in range(3):
                r_cd = CE.get_engine_quota("grok", force=False)
                self.assertTrue(r_cd["stale"])
                self.assertFalse(r_cd["refreshing"])
                self.assertEqual(r_cd["quota"]["groups"][0]["name"], "cached-ok")
            self.assertEqual(calls[0], 1, "失败冷却期内绝不可重复触发后台 query_quota 造成轮询风暴")

            # invalidate_engine_probe_cache("grok") 清除冷却，下一次允许再次尝试（测试抛异常与 available=False 均进冷却且保留旧快照）
            CE.invalidate_engine_probe_cache("grok")
            mode[0] = "unavail"
            r_un = CE.get_engine_quota("grok", force=False)
            self.assertTrue(r_un["refreshing"])
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                with CE._BG_REFRESH_LOCK:
                    if "grok" not in CE._QUOTA_REFRESHING:
                        break
                time.sleep(0.02)
            self.assertEqual(calls[0], 2)
            r_un2 = CE.get_engine_quota("grok", force=False)
            self.assertFalse(r_un2["refreshing"])
            self.assertEqual(r_un2["quota"]["groups"][0]["name"], "cached-ok", "后台失败 available=False 不应覆盖旧有效快照")

            # force=True 清除冷却并同步刷新成功
            mode[0] = "ok"
            r_force = CE.get_engine_quota("grok", force=True)
            self.assertFalse(r_force["stale"])
            self.assertFalse(r_force["refreshing"])
            self.assertEqual(r_force["quota"]["groups"][0]["name"], "fresh-ok")
            self.assertEqual(calls[0], 3)

        # 2. Probe SWR 后台刷新异常时同样进入失败冷却，直到 invalidate 或 force=True
        probe_calls = [0]
        with CE._PROBE_CACHE_LOCK:
            CE._PROBE_CACHE["grok:"] = (
                time.monotonic() - (CE._PROBE_TTL_SEC + 60.0),
                {"id": "grok", "installed": True, "executablePath": "/usr/bin/grok", "version": "old-v", "models": []},
            )

        def _boom_detect(eid: str, configured_path: str = ""):
            probe_calls[0] += 1
            raise RuntimeError("probe boom")

        with mock.patch.object(CE, "detect_executable", side_effect=_boom_detect):
            p1 = CE.probe_engine("grok", force=False, include_quota=False)
            self.assertEqual(p1["version"], "old-v")
            dl = time.monotonic() + 3.0
            while time.monotonic() < dl:
                with CE._BG_REFRESH_LOCK:
                    if "grok" not in CE._PROBE_REFRESHING:
                        break
                time.sleep(0.02)
            self.assertEqual(probe_calls[0], 1)

            # 冷却期内不再触发新的后台 probe 线程
            for _ in range(3):
                p_cd = CE.probe_engine("grok", force=False, include_quota=False)
                self.assertEqual(p_cd["version"], "old-v")
            time.sleep(0.05)
            self.assertEqual(probe_calls[0], 1, "probe SWR 失败冷却期内不应重复拉起后台刷新")

            # invalidate 清除冷却
            CE.invalidate_engine_probe_cache("grok")
            with CE._BG_REFRESH_LOCK:
                self.assertNotIn("grok", CE._PROBE_REFRESH_FAIL_AT)


class TestParsersAndGrokLock(unittest.TestCase):
    def test_06_grok_nested_tool_calls_subtypes_and_wait_capable(self) -> None:
        adp = GROK.GrokAdapter()

        # 1. readToolCall started + completed(success) + completed(error)
        ev_r1 = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c_read_1",
            "tool_call": {"readToolCall": {"args": {"path": "/repo/app.py", "offset": 1, "limit": 50}}},
        }))
        self.assertEqual(len(ev_r1), 1)
        self.assertEqual(ev_r1[0]["tool"], "read_file")
        self.assertEqual(ev_r1[0]["state"], "running")
        self.assertEqual(ev_r1[0]["stepId"], "c_read_1")
        self.assertEqual(ev_r1[0]["kind"], "read")

        ev_r2 = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_read_1",
            "tool_call": {
                "readToolCall": {
                    "args": {"path": "/repo/app.py"},
                    "result": {"success": {"content": "hello world", "totalLines": 1}},
                }
            },
        }))
        self.assertEqual(ev_r2[0]["state"], "completed")
        self.assertTrue(ev_r2[0]["ok"])
        self.assertEqual(ev_r2[0]["detail"], "hello world")
        self.assertEqual(ev_r2[0]["stepId"], "c_read_1")

        ev_r_err = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_read_2",
            "tool_call": {
                "readToolCall": {
                    "args": {"path": "/missing.py"},
                    "result": {"error": {"errorMessage": "ENOENT missing.py"}},
                }
            },
        }))
        self.assertEqual(ev_r_err[0]["state"], "failed")
        self.assertFalse(ev_r_err[0]["ok"])
        self.assertIn("ENOENT", ev_r_err[0]["detail"])

        # 2. shellToolCall -> run_command (_is_wait_capable_tool == True), success / failure / spawnError
        ev_s1 = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c_sh_1",
            "tool_call": {"shellToolCall": {"args": {"command": "pytest -q"}}},
        }))
        self.assertEqual(ev_s1[0]["tool"], "run_command")
        self.assertEqual(ev_s1[0]["state"], "running")
        self.assertTrue(CE._is_wait_capable_tool(ev_s1[0]["tool"]))

        ev_s_fail = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_sh_1",
            "tool_call": {
                "shellToolCall": {
                    "args": {"command": "pytest -q"},
                    "result": {"failure": {"command": "pytest -q", "exitCode": 1, "stdout": "1 failed"}},
                }
            },
        }))
        self.assertEqual(ev_s_fail[0]["state"], "failed")
        self.assertFalse(ev_s_fail[0]["ok"])
        self.assertIn("1 failed", ev_s_fail[0]["detail"])

        ev_s_spawn = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_sh_2",
            "tool_call": {
                "shellToolCall": {
                    "args": {"command": "forbidden"},
                    "result": {"spawnError": {"command": "forbidden", "error": "permission refused"}},
                }
            },
        }))
        self.assertEqual(ev_s_spawn[0]["state"], "failed")
        self.assertFalse(ev_s_spawn[0]["ok"])
        self.assertIn("permission refused", ev_s_spawn[0]["detail"])

        # 3. editToolCall -> edit_file
        ev_e = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_ed_1",
            "tool_call": {
                "editToolCall": {
                    "args": {"path": "x.py"},
                    "result": {"success": {"path": "x.py"}},
                }
            },
        }))
        self.assertEqual(ev_e[0]["tool"], "edit_file")
        self.assertEqual(ev_e[0]["state"], "completed")
        self.assertTrue(ev_e[0]["ok"])

        # 4. function -> name + JSON arguments + result.success / error
        ev_fn1 = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "started",
            "call_id": "c_fn_1",
            "tool_call": {
                "function": {
                    "name": "mcp__modot__modot_wait_for_conversations",
                    "arguments": '{"conversation_ids": ["c1"]}',
                }
            },
        }))
        self.assertEqual(ev_fn1[0]["tool"], "mcp__modot__modot_wait_for_conversations")
        self.assertEqual(ev_fn1[0]["args"], {"conversation_ids": ["c1"]})
        self.assertTrue(CE._is_wait_capable_tool(ev_fn1[0]["tool"]))

        ev_fn2 = adp.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "c_fn_1",
            "tool_call": {
                "function": {
                    "name": "mcp__modot__modot_wait_for_conversations",
                    "arguments": '{"conversation_ids": ["c1"]}',
                    "result": {"success": '{"ok": true}'},
                }
            },
        }))
        self.assertEqual(ev_fn2[0]["state"], "completed")
        self.assertTrue(ev_fn2[0]["ok"])
        self.assertIn('"ok": true', ev_fn2[0]["detail"])

        # 5. 验证 _CliTurnState 消费 shellToolCall 时正确进入并退出等待态
        st = CE._CliTurnState(engine_id="grok", adapter=adp, eff_model="", resume_session_id="", started_at=time.monotonic())
        st.consume_line(json.dumps({
            "type": "tool_call",
            "subtype": "started",
            "call_id": "w1",
            "tool_call": {"shellToolCall": {"args": {"command": "sleep 5"}}},
        }))
        self.assertIn("w1", st.active_wait_steps)
        self.assertEqual(st.wait_step_count, 1)
        st.consume_line(json.dumps({
            "type": "tool_call",
            "subtype": "completed",
            "call_id": "w1",
            "tool_call": {"shellToolCall": {"args": {"command": "sleep 5"}, "result": {"success": {"stdout": "ok"}}}},
        }))
        self.assertNotIn("w1", st.active_wait_steps)

    def test_07_grok_workspace_mcp_acquires_agy_workspace_lock(self) -> None:
        with tempfile.TemporaryDirectory(prefix="modot-grok-lock-") as td:
            root = Path(td)
            lock = AGY._agy_workspace_lock(root)
            started = threading.Event()
            finished = threading.Event()
            hook_box: list = []

            def _worker():
                started.set()
                hook_box.append(
                    GROK._prepare_grok_workspace_mcp(str(root), ["python", "-m", "loop.modot_mcp_server"], {"MODOT_MCP_TOKEN": "t1"})
                )
                finished.set()

            lock.acquire()
            try:
                t = threading.Thread(target=_worker, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))
                time.sleep(0.15)
                self.assertFalse(finished.is_set(), "_prepare_grok_workspace_mcp 必须受 _agy_workspace_lock(root) 保护")
            finally:
                lock.release()
            self.assertTrue(finished.wait(timeout=2.0))
            self.assertTrue((root / ".mcp.json").is_file())
            hook_box[0]()
            self.assertFalse((root / ".mcp.json").exists())

    def test_08_qwen_qoder_cursor_workbuddy_kimi_parsers(self) -> None:
        # 1. Qwen / Qoder / Cursor: user/tool_result 闭合步骤 + 重置 _streamed_thinking
        for cls in (QWEN.QwenAdapter, QODER.QoderAdapter, CURSOR.CursorAdapter):
            adp = cls()
            if hasattr(adp, "_streamed_thinking"):
                adp._streamed_thinking = True
            evs_u = adp.parse_line(json.dumps({
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": "tu-42", "content": "done ok", "is_error": False},
                        {"type": "tool_result", "tool_use_id": "tu-43", "content": "boom", "is_error": True},
                    ],
                },
            }))
            self.assertEqual(len(evs_u), 2, f"{cls.__name__} 必须解析 user/tool_result")
            self.assertEqual(evs_u[0]["stepId"], "tu-42")
            self.assertEqual(evs_u[0]["state"], "completed")
            self.assertTrue(evs_u[0]["ok"])
            self.assertEqual(evs_u[1]["stepId"], "tu-43")
            self.assertFalse(evs_u[1]["ok"])
            if hasattr(adp, "_streamed_thinking"):
                self.assertFalse(adp._streamed_thinking, f"{cls.__name__} 收到 user/tool_result 后应重置 _streamed_thinking")

        # 2. Cursor: 嵌套 tool_call 解包 + failed/error subtype
        cur = CURSOR.CursorAdapter()
        ev_c1 = cur.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "failed",
            "call_id": "cur-1",
            "tool_call": {"shellToolCall": {"args": {"command": "npm test"}, "result": {"failure": {"stdout": "err"}}}},
        }))
        self.assertEqual(ev_c1[0]["tool"], "run_command")
        self.assertEqual(ev_c1[0]["state"], "failed")
        self.assertFalse(ev_c1[0]["ok"])

        ev_c2 = cur.parse_line(json.dumps({
            "type": "tool_call",
            "subtype": "error",
            "call_id": "cur-2",
            "tool_call": {"editToolCall": {"args": {"path": "a.ts"}}},
        }))
        self.assertEqual(ev_c2[0]["tool"], "edit_file")
        self.assertEqual(ev_c2[0]["state"], "failed")
        self.assertFalse(ev_c2[0]["ok"])

        # 3. Qoder & WorkBuddy 顶层 tool_call 检查 subtype/status
        for cls in (QODER.QoderAdapter, WB.WorkBuddyAdapter):
            adp = cls()
            ev_done = adp.parse_line(json.dumps({
                "type": "tool_call",
                "subtype": "completed",
                "id": "tc-1",
                "name": "read_file",
                "output": "file content",
            }))
            self.assertEqual(ev_done[0]["state"], "completed")
            self.assertTrue(ev_done[0]["ok"])
            ev_fail = adp.parse_line(json.dumps({
                "type": "tool_call",
                "status": "failed",
                "id": "tc-2",
                "name": "run_command",
                "error": "exit 1",
            }))
            self.assertEqual(ev_fail[0]["state"], "failed")
            self.assertFalse(ev_fail[0]["ok"])

        # 4. Kimi message 忽略 role == "user"，保留 assistant
        kimi = KIMI.KimiAdapter()
        ev_ku = kimi.parse_line(json.dumps({"type": "message", "role": "user", "content": "不要把用户问题当回复回显"}))
        self.assertFalse(any(e.get("type") == "message" for e in ev_ku))
        ev_ka = kimi.parse_line(json.dumps({"type": "message", "role": "assistant", "content": "这是助手回答"}))
        self.assertTrue(any(e.get("type") == "message" and e.get("text") == "这是助手回答" for e in ev_ka))


class TestWarmPoolHardeningSubtaskAndAcp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-audit-warm-")
        self.tmp = Path(self._tmp.name)
        self.work = self.tmp / "ws"
        self.work.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_09_codex_pool_full_does_not_hold_lock_on_close_or_yield(self) -> None:
        pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=1, reap_interval_sec=30.0)
        close_lock_free = [False]

        class _FakeBusy:
            conversation_id = "c-busy"
            busy = True
            last_active_at = time.monotonic()
            proc = None
            model = ""
            external_session_id = ""
            cwd = ""
            turns_served = 0

            def is_alive(self) -> bool:
                return True

        class _FakeOld:
            conversation_id = "c-new"
            busy = False
            last_active_at = time.monotonic()
            fingerprint = ("old",)
            external_session_id = "old-sid"
            turns_served = 1
            proc = None

            def is_alive(self) -> bool:
                return True

            def close(self, *, graceful: bool = False) -> None:
                # 必须在释放 pool._lock 后才调用 old.close()
                got = pool._lock.acquire(blocking=False)
                if got:
                    close_lock_free[0] = True
                    pool._lock.release()

        pool._sessions["c-busy"] = _FakeBusy()  # type: ignore[assignment]
        # 故意把 max_sessions=1 且已有 c-busy 与 c-new（模拟指纹变化需关闭旧会话且剩余槽位全满）
        pool._sessions["c-new"] = _FakeOld()  # type: ignore[assignment]

        gen = pool.run_turn_stream(
            conversation_id="c-new",
            run_id="r1",
            prompt="hi",
            cwd=str(self.work),
            exe="codex.exe",
        )
        try:
            first_line = next(gen)
            meta = json.loads(first_line)
            self.assertEqual(meta.get("fallback"), "pool_full")
            self.assertTrue(close_lock_free[0], "old.close() 必须在释放 self._lock 后执行")
            # 生成器停在 yield 时，self._lock 必须已释放（绝不死锁 status_snapshot / abort_session）
            got_during_yield = pool._lock.acquire(blocking=False)
            self.assertTrue(got_during_yield, "yield pool_full 期间绝不可持有 self._lock")
            if got_during_yield:
                pool._lock.release()
            snap = pool.status_snapshot()
            self.assertEqual(snap["count"], 1)
        finally:
            gen.close()
            pool._sessions.clear()
            pool.shutdown_all()

    def test_10_oneshot_subtask_disables_warm_pool(self) -> None:
        shim = _make_py_shim(
            self.tmp,
            "fake_codex_oneshot",
            "import json\n"
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'sub-th-1'}), flush=True)\n"
            "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'SUB_OK'}}), flush=True)\n"
            "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}), flush=True)\n",
        )
        fake_reg = {
            "workspaces": {},
            "threads": {
                "sub-child-1": {"id": "sub-child-1", "subtaskOf": {"parentId": "p1", "taskId": "t1"}},
                "normal-conv-1": {"id": "normal-conv-1", "handoffFrom": {"conversationId": "p1"}},
            },
            "presets": {},
            "reviews": {},
        }
        warm_calls: list[str] = []

        def _fake_warm(**kwargs):
            warm_calls.append(kwargs["payload"]["conversationId"])
            return None

        with mock.patch.object(W, "registry", return_value=fake_reg), \
             mock.patch.object(CE, "detect_executable", return_value=(str(shim), True)), \
             mock.patch.object(CE, "_try_run_agy_warm_turn", side_effect=_fake_warm):
            res_sub = CE.run_cli_turn(
                engine_id="codex",
                prompt="one-shot subtask",
                cwd=self.work,
                conversation_id="sub-child-1",
                run_id="r-sub",
                mcp_endpoint="http://127.0.0.1:19999/api/v2/cli-engines/mcp-call",
                mcp_token="mmcp_test",
                timeout_sec=10.0,
            )
            self.assertTrue(res_sub["ok"], res_sub)
            self.assertEqual(res_sub["metrics"]["mode"], "oneshot")
            self.assertEqual(warm_calls, [], "一次性 subtaskOf 子任务严禁进入暖池")

            # 非 subtaskOf（包括多轮 handoffFrom 会话）仍正常尝试暖池
            CE.run_cli_turn(
                engine_id="codex",
                prompt="multi-turn child",
                cwd=self.work,
                conversation_id="normal-conv-1",
                run_id="r-norm",
                mcp_endpoint="http://127.0.0.1:19999/api/v2/cli-engines/mcp-call",
                mcp_token="mmcp_test",
                timeout_sec=10.0,
            )
            self.assertEqual(warm_calls, ["normal-conv-1"])

    def test_11_reservation_prevents_max_sessions_and_exclusive_cwd_toctou(self) -> None:
        # 1. AGY StreamJsonWarmPool (exclusive_cwd=True, max_sessions=2): 同目录并发冷启直接返回 cwd_busy
        agy_pool = CWP.StreamJsonWarmPool(CWP.AGY_WARM_SPEC, ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        spawn_entered = threading.Event()
        spawn_release = threading.Event()
        orig_spawn = agy_pool._spawn_session

        def _gated_spawn(**kwargs):
            spawn_entered.set()
            spawn_release.wait(timeout=3.0)
            raise CWP._WarmAbortedError("stop test")

        agy_pool._spawn_session = _gated_spawn  # type: ignore[method-assign]
        t1_out: list[str] = []
        t1 = threading.Thread(
            target=lambda: t1_out.extend(agy_pool.run_turn_stream(
                conversation_id="c1", run_id="r1", prompt="hi", cwd=str(self.work), exe="agy.exe",
            )),
            daemon=True,
        )
        t1.start()
        self.assertTrue(spawn_entered.wait(timeout=2.0))
        t2_out = list(agy_pool.run_turn_stream(
            conversation_id="c2", run_id="r2", prompt="hi", cwd=str(self.work), exe="agy.exe",
        ))
        self.assertEqual(json.loads(t2_out[0]).get("fallback"), "cwd_busy")
        spawn_release.set()
        t1.join(timeout=2.0)
        agy_pool._spawn_session = orig_spawn  # type: ignore[method-assign]
        agy_pool.shutdown_all()

        # 2. CodexAppServerPool (max_sessions=1): 并发冷启绝不绕过 max_sessions
        cx_pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=1, reap_interval_sec=30.0)
        cx_entered = threading.Event()
        cx_release = threading.Event()

        def _gated_cx_spawn(**kwargs):
            cx_entered.set()
            cx_release.wait(timeout=3.0)
            raise CWP._WarmAbortedError("stop test")

        cx_pool._spawn_process = _gated_cx_spawn  # type: ignore[method-assign]
        c1_out: list[str] = []
        tc1 = threading.Thread(
            target=lambda: c1_out.extend(cx_pool.run_turn_stream(
                conversation_id="cx1", run_id="r1", prompt="hi", cwd=str(self.work), exe="codex.exe",
            )),
            daemon=True,
        )
        tc1.start()
        self.assertTrue(cx_entered.wait(timeout=2.0))
        c2_out = list(cx_pool.run_turn_stream(
            conversation_id="cx2", run_id="r2", prompt="hi", cwd=str(self.work), exe="codex.exe",
        ))
        self.assertEqual(json.loads(c2_out[0]).get("fallback"), "pool_full")
        cx_release.set()
        tc1.join(timeout=2.0)
        cx_pool.shutdown_all()

    def test_12_codex_wait_response_abort_and_client_startup_stop_no_double_exec(self) -> None:
        # 1. CodexAppServerSession.wait_response 在 abort_event 置位后立刻中止
        fake_proc = mock.MagicMock()
        fake_proc.pid = None
        fake_proc.poll.return_value = None
        fake_proc.stdin = io.StringIO()
        fake_proc.stdout = io.StringIO("")
        fake_proc.stderr = io.StringIO("")
        sess = CSP.CodexAppServerSession(
            conversation_id="cx-abort-1",
            fingerprint=("cx",),
            cwd=str(self.work),
            model="",
            permission_mode="workspace",
            proc=fake_proc,
            warm_mcp_token="",
        )
        # 避免 EOF 提前结束，往队列放一个无关消息并让 wait_response 阻塞
        sess.msg_queue.get(timeout=1.0)  # 排空 EOF None
        threading.Timer(0.15, sess.abort_event.set).start()
        t0 = time.monotonic()
        with self.assertRaises(CWP._WarmAbortedError):
            sess.wait_response(99, timeout=10.0)
        self.assertLess(time.monotonic() - t0, 2.0 * _TIME_SCALE)
        sess.close()

        # 2. 端到端 HTTP：Codex 慢握手期间发出 _modot_warm_starting，客户端 t=0 轮询 should_stop() 并在 <2s 中止且不回退 oneshot；
        #    以及服务端返回 fallback 时，客户端在回退 oneshot 前必先调 /warm-stop！
        shim_hang_init = _make_py_shim(
            self.tmp,
            "fake_codex_hang_init",
            "import json, sys, time\n"
            "for raw in sys.stdin:\n"
            "    s = raw.strip()\n"
            "    if not s: continue\n"
            "    req = json.loads(s)\n"
            "    if req.get('method') == 'initialize':\n"
            "        time.sleep(15.0)\n"
            "        break\n",
        )
        pool = CSP.CodexAppServerPool(ttl_sec=30.0, max_sessions=2, reap_interval_sec=30.0)
        warm_stop_hits: list[str] = []
        seen_starting: list[bool] = []
        starting_ev = threading.Event()
        mode_box = ["hang"]

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == "/api/v2/cli-engines/warm-stop":
                    warm_stop_hits.append(str(body.get("conversationId") or ""))
                    pool.abort_session(body.get("conversationId") or "")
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
                    if mode_box[0] == "fallback":
                        for ln in (
                            json.dumps({"_modot_warm": True, "_modot_warm_starting": True, "engineId": "codex", "warmHit": False, "pid": 1}),
                            json.dumps({"_modot_warm": True, "fallback": "codex_app_server_init:simulated"}),
                        ):
                            self.wfile.write((ln + "\n").encode("utf-8"))
                            self.wfile.flush()
                        return
                    for ln in pool.run_turn_stream(
                        conversation_id=body["conversationId"],
                        run_id=body["runId"],
                        prompt=body["prompt"],
                        cwd=body["cwd"],
                        exe=str(shim_hang_init),
                        permission_mode="workspace",
                    ):
                        if "_modot_warm_starting" in ln:
                            seen_starting.append(True)
                            starting_ev.set()
                        try:
                            self.wfile.write((ln + "\n").encode("utf-8"))
                            self.wfile.flush()
                        except OSError:
                            break
                    return
                self.send_response(404)
                self.end_headers()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            ep = f"http://127.0.0.1:{port}/api/v2/cli-engines/mcp-call"
            stop_flag = [False]

            def _stop_after_starting():
                starting_ev.wait(timeout=4.0)
                time.sleep(0.15)
                stop_flag[0] = True

            threading.Thread(target=_stop_after_starting, daemon=True).start()
            t0 = time.monotonic()
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_hang_init), True)), \
                 mock.patch.object(CE.CodexAdapter, "build_command", side_effect=AssertionError("停止时绝不应回退 oneshot")):
                res = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="stop during handshake",
                    cwd=self.work,
                    conversation_id="cx-stop-init",
                    run_id="r-stop-1",
                    mcp_endpoint=ep,
                    mcp_token="tok-1",
                    should_stop=lambda: stop_flag[0],
                    timeout_sec=15.0,
                )
            elapsed = time.monotonic() - t0
            self.assertTrue(res.get("stopped"), res)
            self.assertLess(elapsed, 3.5 * _TIME_SCALE, f"慢握手期间点击停止应快速中止，不应卡 15s/27s: {elapsed:.2f}s")
            self.assertIn("cx-stop-init", warm_stop_hits)
            self.assertTrue(seen_starting, "Codex 慢握手前必须先 yield _modot_warm_starting")

            # Case B: fallback 回退 oneshot 前必先调 /warm-stop
            mode_box[0] = "fallback"
            warm_stop_hits.clear()
            shim_ok = _make_py_shim(
                self.tmp,
                "fake_codex_fb",
                "import json\n"
                "print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'FB_OK'}}), flush=True)\n"
                "print(json.dumps({'type': 'turn.completed'}), flush=True)\n",
            )
            with mock.patch.object(CE, "detect_executable", return_value=(str(shim_ok), True)):
                res_fb = CE.run_cli_turn(
                    engine_id="codex",
                    prompt="fallback test",
                    cwd=self.work,
                    conversation_id="cx-fb-stop",
                    run_id="r-fb-1",
                    mcp_endpoint=ep,
                    mcp_token="tok-1",
                    timeout_sec=15.0,
                )
            self.assertTrue(res_fb.get("ok"), res_fb)
            self.assertEqual(res_fb.get("metrics", {}).get("mode"), "oneshot")
            self.assertIn("cx-fb-stop", warm_stop_hits, "回退 oneshot 前必须先调用 _fire_warm_stop()")
        finally:
            srv.shutdown()
            srv.server_close()
            pool.shutdown_all()

    def test_13_graceful_close_reaps_grandchild_and_darwin_ram(self) -> None:
        # 1. macOS process_ram_mb 使用 ps -o rss= 不再恒报 0.0
        fake_ps = mock.MagicMock(returncode=0, stdout="  65536\n")
        with mock.patch.object(sys, "platform", "darwin"), \
             mock.patch.object(subprocess, "run", return_value=fake_ps) as m_run:
            mb = CWP.process_ram_mb(12345)
        self.assertEqual(mb, 64.0)
        m_run.assert_called_once()
        self.assertEqual(m_run.call_args[0][0], ["ps", "-o", "rss=", "-p", "12345"])

        # 2. graceful=True 父进程先退时，StreamJsonWarmSession 与 CodexAppServerSession 仍清理残留孙进程
        for kind in ("stream", "codex"):
            gc_pid_file = self.tmp / f"gc_{kind}.pid"
            parent_script = _make_py_shim(
                self.tmp,
                f"parent_{kind}",
                textwrap.dedent(f"""\
                    import subprocess, sys
                    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                    open({str(gc_pid_file)!r}, "w", encoding="utf-8").write(str(p.pid))
                    print("READY", flush=True)
                    for _ in sys.stdin:
                        pass
                """),
            )
            argv = CE._wrap_windows_argv([str(parent_script)])
            proc = subprocess.Popen(
                argv,
                cwd=str(self.work),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=(not CE.IS_WINDOWS),
                creationflags=CE._CREATE_NO_WINDOW,
            )
            win_job = CWP._attach_win_job(proc)
            if kind == "stream":
                sess = CWP.StreamJsonWarmSession(
                    engine_id="workbuddy",
                    conversation_id=f"c-gc-{kind}",
                    fingerprint=("f",),
                    cwd=str(self.work),
                    model="",
                    proc=proc,
                    warm_mcp_token="",
                    cleanup_hooks=[],
                    temp_files=[],
                    format_turn_payload=lambda s: s + "\n",
                    win_job=win_job,
                )
            else:
                sess = CSP.CodexAppServerSession(
                    conversation_id=f"c-gc-{kind}",
                    fingerprint=("f",),
                    cwd=str(self.work),
                    model="",
                    permission_mode="workspace",
                    proc=proc,
                    warm_mcp_token="",
                    win_job=win_job,
                )
            gc_pid = 0
            try:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not gc_pid_file.is_file():
                    time.sleep(0.05)
                self.assertTrue(gc_pid_file.is_file(), f"孙进程未启动 ({kind})")
                gc_pid = int(gc_pid_file.read_text(encoding="utf-8").strip())
                self.assertTrue(_pid_alive(gc_pid))
                sess.close(graceful=True)
                # 等待系统回收进程表条目
                dl2 = time.monotonic() + 3.0
                while time.monotonic() < dl2 and _pid_alive(gc_pid):
                    time.sleep(0.05)
                self.assertFalse(_pid_alive(gc_pid), f"{kind} close(graceful=True) 必须清理残留孙进程 (pid={gc_pid})")
            finally:
                sess.close(graceful=False)
                if gc_pid and _pid_alive(gc_pid):
                    if sys.platform == "win32":
                        subprocess.run(["taskkill", "/F", "/PID", str(gc_pid)], capture_output=True)
                    else:
                        try:
                            os.kill(gc_pid, 9)
                        except OSError:
                            pass

    def test_14_acp_emit_ir_wait_tracking_and_reader_join(self) -> None:
        adp = CE.get_adapter("agy")
        state = CE._CliTurnState(engine_id="agy", adapter=adp, eff_model="", resume_session_id="", started_at=time.monotonic())

        # 模拟已有审批等待键 acp_appr:1
        state.active_wait_steps.add("acp_appr:1")

        # 1. 长命令 running -> 加入 active_wait_steps
        ACP._emit_ir_to_state(state, CE.ir_step("运行命令", kind="run", state="running", step_id="tc-1", tool="run_command"))
        self.assertIn("tc-1", state.active_wait_steps)
        self.assertEqual(state.wait_step_count, 1)

        # 2. 长命令 completed -> 移除 tc-1 但保留 acp_appr:1
        ACP._emit_ir_to_state(state, CE.ir_step("运行命令", kind="run", state="completed", step_id="tc-1", tool="run_command"))
        self.assertNotIn("tc-1", state.active_wait_steps)
        self.assertIn("acp_appr:1", state.active_wait_steps)
        self.assertEqual(state.step_count, 1)

        # 3. 异步子代理工具 -> 置位 has_async_background
        ACP._emit_ir_to_state(state, CE.ir_step("派发子代理", kind="subagent", state="completed", step_id="tc-2", tool="invoke_subagent"))
        self.assertTrue(state.has_async_background)

        # 4. 验证 run_acp_approval_turn 的 finally 在关闭 stdout/stderr 前先 join 读线程
        shim_acp = _make_py_shim(
            self.tmp,
            "fake_acp_join",
            "import json, sys\n"
            "for raw in sys.stdin:\n"
            "    s = raw.strip()\n"
            "    if not s: continue\n"
            "    m = json.loads(s)\n"
            "    meth, mid = m.get('method'), m.get('id')\n"
            "    if meth == 'initialize':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'protocolVersion': 1}}), flush=True)\n"
            "    elif meth == 'session/new':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'sessionId': 'acp-j-1'}}), flush=True)\n"
            "    elif meth == 'session/prompt':\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'tool_call', 'toolCallId': 't1', 'name': 'run_command', 'status': 'in_progress'}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'tool_call_update', 'toolCallId': 't1', 'name': 'run_command', 'status': 'completed'}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'method': 'session/update', 'params': {'update': {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'ACP_JOIN_OK'}}}}), flush=True)\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': {'stopReason': 'end_turn'}}), flush=True)\n"
            "        break\n",
        )
        st2 = CE._CliTurnState(engine_id="agy", adapter=adp, eff_model="", resume_session_id="", started_at=time.monotonic())
        res = ACP.run_acp_approval_turn(
            engine_id="agy",
            exe=str(shim_acp),
            prompt="hi",
            cwd=str(self.work),
            conversation_id="c-acp-j",
            run_id="r-acp-j",
            state=st2,
            started_at=time.monotonic(),
            idle_limit=10.0,
            wait_limit=20.0,
            wall_limit=30.0,
        )
        self.assertIsNotNone(res)
        self.assertEqual(res["rc"], 0)
        self.assertEqual(st2.wait_step_count, 1)
        self.assertEqual("".join(st2.message_chunks), "ACP_JOIN_OK")


if __name__ == "__main__":
    unittest.main()
