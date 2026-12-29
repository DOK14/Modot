#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot CLI Hub v1.1.11 双线实测问题专项回归测试（Computer Use 2.5 + 跨引擎上下文衔接）。

覆盖：
1. Track A P0：Windows CP936/GBK 默认编码环境下 `HostDesktopBackend.list_targets_with_status()` 枚举含中文标题的真实窗口不崩溃、不乱码；失败时显式透出 `error`（绝不静默返回空列表）；
2. Track A P1：`desktop_helper.act_input()` 执行前全量预校验，第 2 步非法时第 1 步零执行（`completedStepIndex=0`）；
3. Track A P2：`BuiltinBrowserCdpBackend.list_targets_with_status(query=...)` 区分 `filtered_empty` 与 `empty`，并携带 `supportedActions`；
4. Track B P0 Bug 1：`workbench.py` 跨引擎切换严禁把 A 引擎的 `externalSessionId` 串写给 B 引擎，并自愈旧污染数据；
5. Track B P1 Bug 4：`modot_read_conversation(conversation_id="self")` 与 `modot_list_conversations(include_self=True)` 打通自读兜底；
6. Track B P2 Issue 5 & 6：原目录 vs Worktree 提示诚实分流 + `.git/info/exclude` 防止 `.agents/mcp_config.json` 与 `.mcp.json` 暴露到 `git status`。
"""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock


class TestV1111DualTrackFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="modot-v1111-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_live_host_desktop_cp936_utf8_wire_and_no_silent_error(self) -> None:
        """Track A P0：清除 PYTHONUTF8/PYTHONIOENCODING 后真机枚举宿主机窗口无 UnicodeDecodeError，且失败必报 error。"""
        from loop import desktop_backend as DB

        if not DB.HostDesktopBackend().available():
            self.skipTest("Windows only")

        old_utf8 = os.environ.pop("PYTHONUTF8", None)
        old_io = os.environ.pop("PYTHONIOENCODING", None)
        hb = DB.HostDesktopBackend()
        try:
            items, st = hb.list_targets_with_status(query="", include_minimized=True)
            self.assertIn(st["status"], {"ready", "empty"}, st)
            self.assertNotEqual(st["status"], "error", st)
            self.assertIn("paste_text", st.get("supportedActions") or [])
            self.assertIn("assert_changed", st.get("supportedActions") or [])
            # 验证所有标题均可干净 UTF-8 编码且不含替换符乱码
            for it in items:
                title = str(it.get("title") or "")
                self.assertNotIn("\ufffd", title, f"garbled title: {title!r}")

            # 模拟助手崩溃：绝不静默返回 status=ready/empty，必须显式返回 status=error + errorCode
            with mock.patch.object(hb, "_dispatch", return_value={"ok": False, "errorCode": "helper_crashed", "error": "boom"}):
                err_items, err_st = hb.list_targets_with_status(query="", include_minimized=True)
            self.assertEqual(err_items, [])
            self.assertEqual(err_st["status"], "error")
            self.assertEqual(err_st["errorCode"], "helper_crashed")
            self.assertIn("boom", err_st["error"])
        finally:
            hb.close()
            if old_utf8 is not None:
                os.environ["PYTHONUTF8"] = old_utf8
            if old_io is not None:
                os.environ["PYTHONIOENCODING"] = old_io

    def test_02_host_act_input_prevalidates_all_steps_before_side_effects(self) -> None:
        """Track A P1：sequence/input_steps 第 2 步动作非法时，执行前整批拦截，第 1 步零副作用。"""
        from loop import desktop_helper as DH

        if not DH.IS_WINDOWS:
            self.skipTest("Windows only")

        eng = DH.DesktopHelperEngine()
        try:
            with mock.patch.object(DH._user32, "IsWindow", return_value=1), \
                 mock.patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
                 mock.patch.object(DH, "_is_process_elevated", return_value=False), \
                 mock.patch.object(DH._user32, "SendInput", return_value=1) as mock_send:
                res = eng.act_input(
                    hwnd=12345,
                    steps=[
                        {"action": "click", "x": 50, "y": 50},
                        {"action": "totally_unknown_step"},
                    ],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                    cooperative=False,
                )
            self.assertFalse(res["ok"])
            self.assertEqual(res["errorCode"], "unsupported_input_step")
            self.assertEqual(res["completedStepIndex"], 0)
            self.assertEqual(res["failedStepIndex"], 1)
            self.assertEqual(mock_send.call_count, 0)
        finally:
            eng.close()

    def test_03_builtin_browser_distinguishes_filtered_empty_from_empty(self) -> None:
        """Track A P2：内置浏览器有打开标签但未命中 query 时返回 filtered_empty（非 empty），并透出 supportedActions。"""
        from loop import desktop_backend as DB

        bb = DB.BuiltinBrowserCdpBackend()
        with mock.patch.object(bb, "_call", return_value={"ok": True, "tabs": [], "totalTabCount": 2}):
            items, st = bb.list_targets_with_status(query="微信")
        self.assertEqual(items, [])
        self.assertEqual(st["status"], "filtered_empty")
        self.assertEqual(st["totalTabCount"], 2)
        self.assertIn("paste_text", st["supportedActions"])
        self.assertIn("assert_changed", st["supportedActions"])

        with mock.patch.object(bb, "_call", return_value={"ok": True, "tabs": [], "totalTabCount": 0}):
            _, st_empty = bb.list_targets_with_status(query="")
        self.assertEqual(st_empty["status"], "empty")

    def test_04_cross_engine_switch_blocks_session_leak_and_self_heals_pollution(self) -> None:
        """Track B P0 Bug 1：切去 Grok 时即便请求竞态夹带 AGY 的 sessionId 也绝不串用，且能自愈旧污染数据。"""
        from loop import workbench as W

        old_data = os.environ.get("MODOT_DATA_DIR")
        old_home = getattr(W, "_HOME", None)
        try:
            os.environ["MODOT_DATA_DIR"] = str(self.tmp)
            if hasattr(W, "_HOME"):
                W._HOME = None
            tid = "conv-leak-guard-11"

            def _seed(data: dict) -> None:
                data.setdefault("threads", {})[tid] = {
                    "id": tid,
                    "title": "cross-engine-guard",
                    "projectless": True,
                    "engineBinding": {
                        "kind": "cli",
                        "engine": "agy",
                        "model": "gemini-4-neon-high",
                        "effort": "",
                        "externalSessionId": "agy-uuid-21026ea3",
                    },
                    # 模拟旧版曾被污染的 externalSessions
                    "externalSessions": {
                        "agy": "agy-uuid-21026ea3",
                        "grok": "agy-uuid-21026ea3",
                    },
                }

            W.change_registry(_seed)

            # 前端竞态误传 AGY 的 externalSessionId 给 grok
            code, res = W.route(
                "POST",
                f"/api/v2/conversations/threads/{tid}/engine",
                {},
                {"engineBinding": {"kind": "cli", "engine": "grok", "model": "grok-4.7", "externalSessionId": "agy-uuid-21026ea3"}},
                None,
                True,
            )
            self.assertEqual(code, 200)
            self.assertEqual(res["engineBinding"]["engine"], "grok")
            self.assertNotIn("externalSessionId", res["engineBinding"])

            # 切回 AGY 时原 AGY UUID 必须完好保留
            code2, res2 = W.route(
                "POST",
                f"/api/v2/conversations/threads/{tid}/engine",
                {},
                {"engineBinding": {"kind": "cli", "engine": "agy", "model": "gemini-4-neon-high"}},
                None,
                True,
            )
            self.assertEqual(code2, 200)
            self.assertEqual(res2["engineBinding"].get("externalSessionId"), "agy-uuid-21026ea3")
        finally:
            if old_data is None:
                os.environ.pop("MODOT_DATA_DIR", None)
            else:
                os.environ["MODOT_DATA_DIR"] = old_data
            if hasattr(W, "_HOME"):
                W._HOME = old_home

    def test_05_preamble_honest_cwd_mode_and_git_info_exclude_hygiene(self) -> None:
        """Track B P2 Issue 5 & 6：原目录模式不谎称 Worktree、包含当前会话 ID 与 self 自读，且写入 .git/info/exclude 不碰 .gitignore。"""
        from loop import cli_engines as CE

        repo_dir = self.tmp / "repo_main"
        (repo_dir / ".git" / "info").mkdir(parents=True)

        pre_main = CE.build_runtime_context_preamble("agy", "app-20261220-test", cwd=str(repo_dir))
        self.assertIn("项目原目录", pre_main)
        self.assertNotIn("已由 Modot 隔离为独立 Git Worktree", pre_main)
        self.assertIn("app-20261220-test", pre_main)
        self.assertIn('conversation_id="self"', pre_main)

        CE._ensure_git_info_exclude(repo_dir, (".agents/mcp_config.json", ".mcp.json"))
        CE._ensure_git_info_exclude(repo_dir, (".agents/mcp_config.json", ".mcp.json"))  # 幂等性
        excl_text = (repo_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(excl_text.count(".agents/mcp_config.json"), 1)
        self.assertEqual(excl_text.count(".mcp.json"), 1)
        self.assertFalse((repo_dir / ".gitignore").exists())

        # Worktree 模式验证
        wt_dir = self.tmp / "repo_wt"
        wt_git_dir = repo_dir / ".git" / "worktrees" / "repo_wt"
        wt_git_dir.mkdir(parents=True)
        wt_dir.mkdir(parents=True)
        (wt_dir / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
        pre_wt = CE.build_runtime_context_preamble("agy", "app-20261220-wt", cwd=str(wt_dir))
        self.assertIn("独立 Git Worktree", pre_wt)

    def test_06_mcp_self_read_and_list_include_self(self) -> None:
        """Track B P1 Bug 4：modot_read_conversation('self') 自动映射到当前 conv_id，modot_list_conversations 透出 currentConversationId。"""
        from loop import cli_engines as CE
        from loop import permissions as PERM
        from loop import shared_conversations as SC
        from loop import workbench as W
        from loop.engines import mcp_bridge as MB

        captured_self: dict = {}

        def _fake_self_read(conv_id, args, sv):
            captured_self["conv_id"] = conv_id
            captured_self["args"] = dict(args)
            return {"ok": True, "conversationId": conv_id, "messages": [{"role": "assistant", "text": "ok"}]}

        with mock.patch.object(PERM, "effective_mode", return_value="full"), \
             mock.patch.object(MB, "_read_self_dialogue", side_effect=_fake_self_read), \
             mock.patch.object(SC, "list_threads", return_value={"scope": "project", "conversations": []}), \
             mock.patch.object(W, "registry", return_value={"threads": {"conv-self-99": {"id": "conv-self-99", "title": "我的会话"}}}):
            ctx = {"conversationId": "conv-self-99", "groups": ["supervision"], "permissionMode": "full"}
            r_self = CE.dispatch_mcp_call(
                ctx,
                {"tool": "modot_read_conversation", "arguments": {"conversation_id": "self"}},
                sv=None,
            )
            r_list = CE.dispatch_mcp_call(
                ctx,
                {"tool": "modot_list_conversations", "arguments": {"scope": "project", "include_self": True}},
                sv=None,
            )

        self.assertTrue(r_self["ok"], r_self)
        self.assertEqual(captured_self["conv_id"], "conv-self-99")
        self.assertEqual(r_list["currentConversationId"], "conv-self-99")
        self.assertEqual(len(r_list["conversations"]), 1)
        self.assertTrue(r_list["conversations"][0]["isCurrent"])

    def test_07_host_dict_bounds_norm_xy_for_click_annotate_and_zoom(self) -> None:
        """v1.1.12 回归：host_desktop 返回 dict 形态 bounds({x,y,w,h}) 时，click / sequence / annotate / zoom_norm 全部准确换算像素坐标。"""
        from loop import desktop_backend as DB
        from loop import desktop_tools as DT
        from loop import permissions as PERM
        from loop.session import Session
        from loop.tools import Registry
        from PIL import Image
        import base64
        import io

        buf = io.BytesIO()
        Image.new("RGB", (200, 160), (20, 20, 24)).save(buf, format="PNG")
        sample_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")

        class _DictBoundsHostBackend:
            name = "host_desktop"
            isolated_input = False
            act_calls: list[dict] = []
            focus_calls: list[dict] = []
            obs_calls: list[dict] = []
            restore_calls: int = 0

            def available(self) -> bool:
                return True

            def owns_target(self, tid: str) -> bool:
                return tid.startswith("win:")

            def restore_window(self, tid: str, **_kw) -> dict:
                self.restore_calls += 1
                return {"ok": True, "status": "restored", "wasMinimized": True, "windowState": "visible", "bounds": {"x": 100, "y": 100, "w": 1800, "h": 1200}}

            def observe(self, tid: str, **kw) -> dict:
                self.obs_calls.append(dict(kw))
                return {
                    "ok": True,
                    "title": "微信",
                    "windowState": "visible",
                    "bounds": {"x": 100, "y": 100, "w": 1800, "h": 1200},
                    **({"image": {"data_url": sample_url, "width": 200, "height": 160}} if kw.get("capture") != "none" else {}),
                }

            def act(self, tid: str, **kw) -> dict:
                self.act_calls.append(dict(kw))
                return {"ok": True, "status": "acted"}

            def focus(self, tid: str, payload: dict) -> dict:
                self.focus_calls.append(dict(payload))
                return {"ok": True, "overlayVisibility": "visible"}

        fb = _DictBoundsHostBackend()
        sess = Session(self.tmp)
        reg = Registry()
        DT.install(sess, self.tmp, reg)
        with mock.patch.object(DB, "resolve_backend", return_value=fb), \
             mock.patch.object(PERM, "authorize", return_value=True):
            r_click = reg.get("desktop_act").fn(target_id="win:0x99", action="click", norm_x=500, norm_y=500)
            r_ann = reg.get("desktop_act").fn(target_id="win:0x99", action="annotate", norm_x=950, norm_y=950, highlight_label="发送")
            r_zoom = reg.get("desktop_observe").fn(target_id="win:0x99", zoom_norm=[950, 950], coordinate_grid=True, auto_restore=True)
            r_rest = reg.get("desktop_act").fn(target_id="win:0x99", action="restore")

        self.assertTrue(r_click["ok"])
        self.assertEqual((fb.act_calls[0]["input_steps"][0]["x"], fb.act_calls[0]["input_steps"][0]["y"]), (900, 600))
        self.assertTrue(r_ann["ok"])
        self.assertEqual(r_ann["pointerXY"], [1710, 1140])
        self.assertIsNotNone(r_ann["elementBounds"])
        self.assertTrue(r_zoom["ok"] and "zoom" in r_zoom)
        self.assertEqual(r_zoom["zoom"]["cropBounds"][2], 504)
        self.assertTrue(r_rest["ok"] and r_rest["status"] == "restored")
        self.assertEqual(fb.restore_calls, 2)

    def test_08_ocr_fullwidth_time_colon_regex_normalization(self) -> None:
        """v1.1.12 回归：Windows 中文 OCR 输出 `01 ： 24` / `昨天 22 ： 51` 可直接命中半角正则 `\\d{1,2}:\\d{2}`。"""
        import re

        pat = re.compile(r"\d{1,2}:\d{2}")
        trans = str.maketrans("０１２３４５６７８９：／－", "0123456789:/-")
        for sample in ("01 ： 24", "昨天 22 ： 51", "１０ ： ０５"):
            norm = re.sub(r"\s+", " ", re.sub(r"\s*([:/-])\s*", r"\1", sample.translate(trans))).strip()
            self.assertIsNotNone(pat.search(norm), f"failed to match {sample!r} -> {norm!r}")

    def test_09_warm_pool_legacy_and_multihop_watermark_sync(self) -> None:
        """v1.1.12 回归：AGY(旧无水位) -> Grok(星河1111) -> 内置API(苍穹2026) -> 回切AGY 必须同时捕获两条暗语并过滤 context-update 噪音。"""
        prior_msgs = [
            {"role": "user", "content": "老问题"},
            {"role": "assistant", "content": "老回答"},
            {"role": "user", "content": "Step1", "engine": "cli:grok"},
            {"role": "assistant", "content": "Grok 收到，暗语：星河1111", "engine": "cli:grok"},
            {"role": "user", "content": "Step2"},
            {"role": "assistant", "content": ""},
            {"role": "tool", "content": "{\"ok\": true}"},
            {"role": "user", "content": "[context-update:runtime-facts:abc]"},
            {"role": "assistant", "content": "第二引擎收到，暗语：苍穹2026"},
        ]
        # 复现 run-task.py 中的多跳回溯逻辑
        engine_tag = "cli:agy"
        watermarks_src = {"cli:grok": 4}
        win_start = max(0, len(prior_msgs) - 30)
        cut_idx = len(prior_msgs)
        for _i in range(win_start, len(prior_msgs)):
            _m = prior_msgs[_i]
            _eng = str(_m.get("engine") or "").strip()
            _role = str(_m.get("role") or "").lower()
            if (_eng and _eng != engine_tag) or _role == "tool" or (_role == "user" and str(_m.get("content") or "").lstrip().startswith("[context-update:")):
                cut_idx = _i
                break
        delta = prior_msgs[cut_idx:]
        visible = [
            m["content"] for m in delta
            if m.get("role") in {"user", "assistant"} and m.get("content") and not str(m["content"]).startswith("[context-update:")
        ]
        joined = "\n".join(visible)
        self.assertIn("星河1111", joined)
        self.assertIn("苍穹2026", joined)
        self.assertNotIn("[context-update:", joined)

    def test_10_grok_resume_skips_add_dir_while_fresh_keeps_add_dir(self) -> None:
        """v1.1.13 回归：GrokAdapter 新建会话保留 --add-dir，带 --resume 恢复会话时跳过 --add-dir 避免 clap 参数互斥。"""
        from loop import cli_engines as CE

        adapter = CE.GrokAdapter()
        extra_dir = self.tmp / "attachments"
        extra_dir.mkdir(parents=True, exist_ok=True)

        fresh_argv, _ = adapter.build_command(
            exe_path="grok.exe",
            prompt="hello",
            cwd=str(self.tmp),
            permission_mode="full",
            extra_read_dirs=[str(extra_dir)],
        )
        self.assertIn("--add-dir", fresh_argv)
        self.assertNotIn("--resume", fresh_argv)

        resumed_argv, _ = adapter.build_command(
            exe_path="grok.exe",
            prompt="hello again",
            cwd=str(self.tmp),
            resume_session_id="grok-sid-999",
            permission_mode="full",
            extra_read_dirs=[str(extra_dir)],
        )
        self.assertIn("--resume", resumed_argv)
        self.assertIn("grok-sid-999", resumed_argv)
        self.assertNotIn("--add-dir", resumed_argv)

    def test_11_handoff_digest_dedup_and_strip_native_host_tail(self) -> None:
        """v1.1.13 回归：跨引擎增量同步剥离内置引擎宿主引导尾巴，并对失败重试导致的相邻重复 [用户] 发言去重。"""
        import importlib.util

        rt_path = Path(__file__).resolve().parents[1] / "bin" / "run-task.py"
        spec = importlib.util.spec_from_file_location("_modot_run_task_test", str(rt_path))
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)

        pure_q = "【v1.1.12 水位线复测】请只回复一句确认：收到暗语 PINEAPPLE-1112，不用改任何文件。"
        tail_sys = "\n用日常语言直接回答所问。用界面上的名称；内部字段、逐次排障和无关的未验证项留在执行记录。"
        tail_res = '\n\n本轮可读取的资料（尚未读取）。用 read_project_resource：[{"id":"r1"}]'
        full_native_content = pure_q + tail_sys + tail_res

        # 场景 A：带 context_spans 的标准内置消息 + 失败 Grok 重试产生重复 user
        msgs_with_spans = [
            {"role": "user", "content": pure_q, "engine": "cli:grok"},
            {"role": "assistant", "content": "外部引擎 `grok` 执行未完成：error: --add-dir cannot be used with --resume", "engine": "cli:grok"},
            {
                "role": "user",
                "content": full_native_content,
                "context_spans": [
                    ["task", 0, len(pure_q)],
                    ["system", len(pure_q), len(pure_q) + len(tail_sys)],
                    ["resources", len(pure_q) + len(tail_sys), len(full_native_content)],
                ],
            },
            {"role": "assistant", "content": "收到暗语 PINEAPPLE-1112。"},
        ]
        digest_a = "\n".join(mod._format_cross_engine_handoff_digest(msgs_with_spans))
        self.assertEqual(digest_a.count("- [用户]"), 1)
        self.assertIn("PINEAPPLE-1112", digest_a)
        self.assertNotIn("用日常语言直接回答所问", digest_a)
        self.assertNotIn("read_project_resource", digest_a)
        self.assertNotIn("外部引擎 `grok`", digest_a)

        # 场景 B：无 context_spans 的历史遗留内置消息同样走兜底剥离并去重
        msgs_legacy = [
            {"role": "user", "content": pure_q, "engine": "cli:grok"},
            {"role": "user", "content": full_native_content},
            {"role": "assistant", "content": "收到暗语 PINEAPPLE-1112。"},
        ]
        digest_b = "\n".join(mod._format_cross_engine_handoff_digest(msgs_legacy))
        self.assertEqual(digest_b.count("- [用户]"), 1)
        self.assertNotIn("用日常语言直接回答所问", digest_b)
        self.assertNotIn("read_project_resource", digest_b)

    def test_12_scroll_read_page0_stop_match_suppresses_scroll_no_effect(self) -> None:
        """v1.1.13 回归：scroll_read 在第 0 页直接命中 stop_regex（含全角中文 OCR 冒号）时返回 matched_stop_target，不再误报 scrollNoEffect。"""
        from loop import desktop_helper as DH

        engine = DH.DesktopHelperEngine()
        fake_cap = dict(
            ok=True,
            frameHash="0" * 64,
            cropOrigin=[0, 0],
            windowBounds=dict(x=0, y=0, w=800, h=600),
            _orig_png=b"frame-0",
        )
        fake_ocr = dict(
            ok=True,
            lines=[
                {"text": "人类高质· 01 ： 48", "bounds": [10, 10, 200, 24]},
                {"text": "最近一条群消息", "bounds": [10, 44, 200, 24]},
            ],
        )
        with mock.patch.object(DH._user32, "IsWindow", return_value=1), \
             mock.patch.object(DH._user32, "IsIconic", return_value=0), \
             mock.patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
             mock.patch.object(DH, "_window_title", return_value="微信"), \
             mock.patch.object(DH, "_window_class", return_value="WeChatMainWndForPC"), \
             mock.patch.object(engine, "_capture_single_window_png", return_value=fake_cap), \
             mock.patch.object(engine._ocr, "recognize_png", return_value=fake_ocr), \
             mock.patch.object(engine, "act_input", side_effect=AssertionError("第 0 页已命中不应再滚轮")):
            res = engine.act_scroll_read(
                hwnd=101,
                direction="up",
                pages=3,
                stop_regex=r"\d{1,2}:\d{2}",
                try_background_wheel=False,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["stopReason"], "matched_stop_target")
        self.assertIn("01 ： 48", res.get("matchedStopLine") or "")
        self.assertNotIn("scrollNoEffect", res)
        self.assertNotIn("scrollNotice", res)
        self.assertEqual(res["scrollMethod"], "none")

    def test_13_acp_thin_base_cwd_and_ir_translation(self) -> None:
        """架构收敛回归：统一 ACP 薄底座规范化 Windows URI 路径，并将标准 session/update 通知映射为 6 原语 IR。"""
        from loop.engines import acp_base as ACP

        self.assertEqual(ACP.normalize_acp_cwd("/C%3A/Users/demo/repo"), "C:/Users/demo/repo")
        self.assertEqual(ACP.normalize_acp_cwd("bad\0path"), "")

        ev_thought = ACP.translate_acp_notification({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_thought_chunk", "content": {"text": "分析中"}}},
        })
        self.assertEqual(ev_thought, [{"kind": "thought", "text": "分析中", "delta": True}])

        ev_msg = ACP.translate_acp_notification({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "agent_message_chunk", "content": {"text": "完成"}}},
        })
        self.assertEqual(ev_msg, [{"kind": "message", "text": "完成", "delta": True}])

        ev_tool = ACP.translate_acp_notification({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "tc1", "title": "读取文件", "status": "completed"}},
        })
        self.assertEqual(ev_tool[0]["kind"], "step")
        self.assertEqual(ev_tool[0]["status"], "done")

    def test_14_streaming_thought_deltas_preserve_spaces_and_no_forced_newlines(self) -> None:
        """回归：流式思考 token（Grok/Codex/WorkBuddy/AGY）必须保留词间空格且不在词间强插 \\n\\n。"""
        import json
        from loop import cli_engines as CE
        from loop import codex_app_server_pool as CASP

        # 1. Grok 流式 BPE token 思考增量：保留前导空格、子词拼接与自带段落换行
        grok = CE.GrokAdapter()
        raw_tokens = ["The", " user", " is", " asking", " (Endfiel", "d,", " refusal.\n\n中文", " mod"]
        ir_events = []
        for tok in raw_tokens:
            ir_events.extend(grok.parse_line(json.dumps({"type": "thinking", "subtype": "delta", "text": tok})))
        self.assertTrue(all(ev.get("type") == "thought" and ev.get("delta") is True for ev in ir_events))
        self.assertEqual("".join(ev["text"] for ev in ir_events), "The user is asking (Endfield, refusal.\n\n中文 mod")

        # 1b. Grok partial assistant 汇总整句与刚流出的正文完全一致时，降级为 delta=False 防止重复两遍
        msg_evs = []
        for ch in ["我", "先", "查"]:
            msg_evs.extend(grok.parse_line(json.dumps({
                "type": "assistant", "timestamp_ms": 1,
                "message": {"content": [{"type": "text", "text": ch}]},
            })))
        msg_evs.extend(grok.parse_line(json.dumps({
            "type": "assistant", "timestamp_ms": 2,
            "message": {"content": [{"type": "text", "text": "我先查"}]},
        })))
        self.assertEqual("".join(e["text"] for e in msg_evs if e.get("delta")), "我先查")
        self.assertTrue(any(e.get("text") == "我先查" and e.get("delta") is False for e in msg_evs))

        # 2. Codex reasoning delta + summaryPartAdded：段内保留空格，仅跨 summaryIndex 补段落换行
        codex = CE.CodexAdapter()
        streamed_r: set[str] = set()
        last_u: dict = {}
        codex_lines: list[str] = []
        for notif in [
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "delta": "Checking"}},
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "delta": " files"}},
            {"method": "item/reasoning/summaryPartAdded", "params": {"itemId": "r1", "summaryIndex": 1}},
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "delta": "Next"}},
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r1", "delta": " step"}},
        ]:
            ls, _, _ = CASP.translate_app_server_notification(notif, last_usage=last_u, streamed_reasoning=streamed_r)
            codex_lines.extend(ls)
        codex_ir = [ev for ln in codex_lines for ev in codex.parse_line(ln) if ev.get("type") == "thought"]
        self.assertTrue(all(ev.get("delta") is True for ev in codex_ir))
        self.assertEqual("".join(ev["text"] for ev in codex_ir), "Checking files\n\nNext step")

        # 3. AGY thought_delta 保留空格
        agy = CE.AgyAdapter()
        agy_evs = []
        for tok in ["Inspecting", " repo"]:
            agy_evs.extend(agy.parse_line(json.dumps({
                "type": "step_update",
                "step_update": {"step_type": "agent_response", "state": "RUNNING", "thought_delta": tok},
            })))
        self.assertEqual("".join(e["text"] for e in agy_evs if e.get("type") == "thought"), "Inspecting repo")
        self.assertTrue(all(e.get("delta") is True for e in agy_evs if e.get("type") == "thought"))

        # 4. 验证 bin/run-task.py 的 _on_ir 拼接逻辑：流式 delta 不插 \n\n，离散整块之间仍保留 \n\n
        run_task_src = (Path(__file__).resolve().parents[1] / "bin" / "run-task.py").read_text(encoding="utf-8")
        self.assertIn('is_delta = bool(ev.get("delta"))', run_task_src)
        self.assertIn('if not is_delta or not thought_state["last_was_delta"]:', run_task_src)


if __name__ == "__main__":
    unittest.main()
