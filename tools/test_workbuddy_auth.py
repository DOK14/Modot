#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy / CodeBuddy CLI 鉴权态探测、401 流式错误解析与暖池缓存清理单元测试。"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop.engines import workbuddy as WB  # noqa: E402
from loop import cli_engines as CE  # noqa: E402


class TestWorkBuddyAuth(unittest.TestCase):
    def setUp(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache("workbuddy")

    def tearDown(self) -> None:
        WB.clear_workbuddy_auth_failure()
        CE.invalidate_engine_probe_cache("workbuddy")

    def _make_fake_env(self, tmp: Path):
        auth_file = tmp / "CodeBuddyExtension" / "Data" / "Public" / "auth" / "Tencent-Cloud.coding-copilot.info"
        logs_root = tmp / ".codebuddy" / "logs"
        return auth_file, logs_root

    def _fmt_ts(self, epoch: float) -> str:
        dt = datetime.fromtimestamp(epoch)
        return dt.strftime("%Y/%m/%d %H:%M:%S.") + f"{dt.microsecond // 1000:03d}"

    def test_missing_auth_file_reports_unauthenticated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file, logs_root = self._make_fake_env(Path(td))
            with mock.patch.dict(os.environ, {"CODEBUDDY_API_KEY": "", "CODEBUDDY_AUTH_TOKEN": ""}, clear=False), \
                 mock.patch.object(WB, "_workbuddy_auth_file_path", return_value=auth_file), \
                 mock.patch.object(WB, "_latest_codebuddy_log_shows_auth_expired", return_value=False):
                st = WB.WorkBuddyAdapter().check_auth_status("/usr/bin/codebuddy")
            self.assertIsNotNone(st)
            self.assertFalse(st["authenticated"])
            self.assertEqual(st["source"], "workbuddy_local_state")
            self.assertIn("/login", st["detail"])

    def test_logout_marker_overrides_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file, _ = self._make_fake_env(Path(td))
            auth_file.parent.mkdir(parents=True, exist_ok=True)
            auth_file.write_text("{}", encoding="utf-8")
            Path(f"{auth_file}.logged-out").write_text("marker", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEBUDDY_API_KEY": "", "CODEBUDDY_AUTH_TOKEN": ""}, clear=False), \
                 mock.patch.object(WB, "_workbuddy_auth_file_path", return_value=auth_file):
                st = WB.WorkBuddyAdapter().check_auth_status("/usr/bin/codebuddy")
            self.assertIsNotNone(st)
            self.assertFalse(st["authenticated"])

    def test_env_api_key_reports_authenticated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file, _ = self._make_fake_env(Path(td))
            with mock.patch.dict(os.environ, {"CODEBUDDY_API_KEY": "cb-test-key"}, clear=False), \
                 mock.patch.object(WB, "_workbuddy_auth_file_path", return_value=auth_file):
                st = WB.WorkBuddyAdapter().check_auth_status("/usr/bin/codebuddy")
            self.assertIsNotNone(st)
            self.assertTrue(st["authenticated"])
            self.assertEqual(st["source"], "workbuddy_env")

    def test_recent_401_log_after_auth_mtime_marks_expired_and_relogin_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file, logs_root = self._make_fake_env(Path(td))
            auth_file.parent.mkdir(parents=True, exist_ok=True)
            auth_file.write_text("{}", encoding="utf-8")
            t0 = time.time() - 60.0
            os.utime(auth_file, (t0, t0))

            day_dir = logs_root / datetime.fromtimestamp(t0 + 10).strftime("%Y-%m-%d")
            day_dir.mkdir(parents=True, exist_ok=True)
            log_file = day_dir / "session__abc.log"
            # 同一秒内先 success 后 401，毫秒级顺序应判定为 expired
            t_ok = t0 + 10.100
            t_401 = t0 + 10.797
            log_file.write_text(
                f'[{self._fmt_ts(t_ok)}] [Info] [ModelProvider] {{"event_name":"agent.model_call.completed","result":"success"}}\n'
                f'[{self._fmt_ts(t_401)}] [Error] [StreamJsonView] Failed to create result message: 401 Authentication required. Please use /login\n',
                encoding="utf-8",
            )
            os.utime(log_file, (t_401, t_401))

            self.assertTrue(WB._latest_codebuddy_log_shows_auth_expired(t0, logs_root=logs_root))

            # 模拟用户执行 /login 更新了本地会话文件 mtime，旧 401 日志自动失效并恢复已登录
            t_relogin = t_401 + 5.0
            os.utime(auth_file, (t_relogin, t_relogin))
            self.assertFalse(WB._latest_codebuddy_log_shows_auth_expired(t_relogin, logs_root=logs_root))

    def test_newer_auth_refresh_success_clears_earlier_401_in_log(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, logs_root = self._make_fake_env(Path(td))
            t0 = time.time() - 60.0
            day_dir = logs_root / datetime.fromtimestamp(t0 + 10).strftime("%Y-%m-%d")
            day_dir.mkdir(parents=True, exist_ok=True)
            log_file = day_dir / "session__ok.log"
            t_401 = t0 + 10.0
            t_ok = t0 + 20.0
            log_file.write_text(
                f'[{self._fmt_ts(t_401)}] [Warning] [AuthenticationManager] [SignError: Failed to refresh token (session site mismatch)]\n'
                f'[{self._fmt_ts(t_ok)}] [Info] [AuthenticationManager] [] [AuthRefresh] succeeded: durationMs=900\n',
                encoding="utf-8",
            )
            os.utime(log_file, (t_ok, t_ok))
            self.assertFalse(WB._latest_codebuddy_log_shows_auth_expired(t0, logs_root=logs_root))

    def test_parse_401_stream_emits_chinese_attention_not_raw_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            auth_file, _ = self._make_fake_env(Path(td))
            auth_file.parent.mkdir(parents=True, exist_ok=True)
            auth_file.write_text("{}", encoding="utf-8")

            adapter = WB.WorkBuddyAdapter()
            line_asst = json.dumps({
                "type": "assistant",
                "session_id": "sess-1",
                "message": {
                    "role": "assistant",
                    "stop_reason": None,
                    "content": [{"type": "text", "text": "401 Unauthorized"}],
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                },
            })
            line_res = json.dumps({
                "type": "result",
                "subtype": "error_during_execution",
                "is_error": True,
                "session_id": "sess-1",
                "errors": [
                    "401 Authentication required. Please use /login command to sign in to your account (target: https://copilot.tencent.com)"
                ],
                "errors_info": [
                    {"status": 401, "code": 401, "category": "auth", "details": "401 Authentication required"}
                ],
            })
            with mock.patch.dict(os.environ, {"CODEBUDDY_API_KEY": "", "CODEBUDDY_AUTH_TOKEN": ""}, clear=False), \
                 mock.patch.object(WB, "_workbuddy_auth_file_path", return_value=auth_file), \
                 mock.patch.object(WB, "_latest_codebuddy_log_shows_auth_expired", return_value=False):
                evs1 = adapter.parse_line(line_asst)
                evs2 = adapter.parse_line(line_res)

                self.assertFalse(any(e["type"] == "message" for e in evs1 + evs2))
                att_evs = [e for e in evs1 + evs2 if e["type"] == "attention"]
                self.assertTrue(len(att_evs) >= 2)
                self.assertIn("/logout", att_evs[0]["text"])
                self.assertIn("/login", att_evs[0]["text"])

                # 运行期 401 记录应立即让 check_auth_status 转为未登录
                st = adapter.check_auth_status("/usr/bin/codebuddy")
                self.assertIsNotNone(st)
                self.assertFalse(st["authenticated"])
                self.assertEqual(st["source"], "workbuddy_runtime_401")

                # 成功 result 应清除运行期 401 记录
                evs_ok = adapter.parse_line(json.dumps({"type": "result", "subtype": "success", "result": "OK"}))
                self.assertTrue(any(e["type"] == "message" and e["text"] == "OK" for e in evs_ok))
                st2 = adapter.check_auth_status("/usr/bin/codebuddy")
                self.assertTrue(st2["authenticated"])

    def test_normal_assistant_text_mentioning_401_is_not_intercepted(self) -> None:
        adapter = WB.WorkBuddyAdapter()
        line_normal = json.dumps({
            "type": "assistant",
            "message": {
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": "HTTP 401 Unauthorized 表示登录凭证无效"}],
                "usage": {"input_tokens": 120, "output_tokens": 18},
            },
        })
        evs = adapter.parse_line(line_normal)
        self.assertTrue(any(e["type"] == "message" and "401 Unauthorized" in e["text"] for e in evs))
        self.assertFalse(any(e["type"] == "attention" for e in evs))

    def test_non_auth_result_error_emits_attention(self) -> None:
        adapter = WB.WorkBuddyAdapter()
        evs = adapter.parse_line(json.dumps({
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "errors": ["503 Service Unavailable"],
        }))
        att = [e for e in evs if e["type"] == "attention"]
        self.assertEqual(len(att), 1)
        self.assertIn("503 Service Unavailable", att[0]["text"])


if __name__ == "__main__":
    unittest.main()
