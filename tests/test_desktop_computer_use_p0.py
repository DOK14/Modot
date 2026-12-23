#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot Computer Use P0 回归测试：
覆盖 Windows 原生 OCR 预热引擎、中英文空格清洗与词级精准定位、局部放大坐标还原、
窗口尺寸变更作废旧点击、按当前画面文字实时点击与重名消歧、长聊天自动翻页去重拼接、
以及 desktop_act 新视觉原语的双线权限分流。
"""
from __future__ import annotations

import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_helper as DH
from loop import desktop_ocr as OCR
from loop import desktop_tools as DT
from loop import permissions as PERM
from loop import tools as TOOLS


def _render_chat_png(lines: list[tuple[int, int, str]], *, size=(540, 240), font_size=16) -> bytes:
    img = Image.new("RGB", size, (28, 28, 28))
    draw = ImageDraw.Draw(img)
    font = None
    for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
        if Path(fp).exists():
            font = ImageFont.truetype(fp, font_size)
            break
    for x, y, text in lines:
        draw.text((x, y), text, fill=(240, 240, 240), font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class DesktopOcrAndStitchTests(unittest.TestCase):
    def test_cjk_normalization_and_match_key(self):
        self.assertEqual(OCR.clean_display_text("兴 师 启 动 （ 20 ）"), "兴师启动（20）")
        self.assertEqual(OCR.normalize_match_key("兴 师 启 动 （ 20 ）"), OCR.normalize_match_key("兴师启动(20)"))
        self.assertEqual(OCR.normalize_match_key("Send   Message"), "sendmessage")

    def test_scroll_stitch_up_chat_history_and_boundary(self):
        # 第 0 页在最底部，往上滚第 1 页露出更早消息并有 2 行重叠，第 2 页重复触顶
        pages = [
            ["老王: 收到，明天发版", "小李: 测试已经全绿", "我: 好的，我先合并"],
            ["张三: 下午三点评审", "老王: 收到，明天发版", "小李: 测试已经全绿"],
            ["张三: 下午三点评审", "老王: 收到，明天发版", "小李: 测试已经全绿"],
        ]
        res = OCR.stitch_scroll_pages(pages, direction="up")
        self.assertEqual(res["lines"], [
            "张三: 下午三点评审",
            "老王: 收到，明天发版",
            "小李: 测试已经全绿",
            "我: 好的，我先合并",
        ])
        self.assertEqual(res["duplicatePages"], 1)
        self.assertTrue(res["pageSummaries"][-1]["duplicatePage"])

    def test_scroll_stitch_down_chat_list_with_minor_ocr_jitter(self):
        pages = [
            ["兴师启动(20)", "研发一群", "产品反馈群"],
            ["研发—群", "产品反馈群", "设计评审", "运维告警"],
        ]
        res = OCR.stitch_scroll_pages(pages, direction="down")
        self.assertEqual(res["lines"], ["兴师启动(20)", "研发一群", "产品反馈群", "设计评审", "运维告警"])
        self.assertEqual(res["pageSummaries"][1]["overlapLines"], 2)

    @unittest.skipUnless(sys.platform == "win32", "Windows native Media.Ocr test")
    def test_windows_ocr_worker_real_upscale_and_word_targeting(self):
        png = _render_chat_png([
            (20, 22, "兴师启动 (20)"),
            (20, 74, "确定    取消"),
            (20, 128, "产品讨论群"),
        ])
        worker = OCR.WindowsOcrWorker()
        try:
            res = worker.recognize_png(png, offset_xy=(100, 50), scale=2.0)
            self.assertTrue(res["ok"], res)
            self.assertGreaterEqual(len(res["lines"]), 3)
            hit_group = OCR.match_ocr_targets(res["lines"], "兴师启动(20)")
            self.assertTrue(hit_group, res["lines"])
            # 确认坐标已正确加回 crop offset (100, 50) 且按 scale 缩放回 1:1 窗口坐标
            self.assertGreaterEqual(hit_group[0]["bounds"][0], 110)
            self.assertLessEqual(hit_group[0]["bounds"][0], 145)
            self.assertGreaterEqual(hit_group[0]["bounds"][1], 60)
            self.assertLessEqual(hit_group[0]["bounds"][1], 95)

            hit_cancel = OCR.match_ocr_targets(res["lines"], "取消")
            hit_ok = OCR.match_ocr_targets(res["lines"], "确定")
            self.assertTrue(hit_cancel and hit_ok, res["lines"])
            # 「取消」的点击中心必须明显位于「确定」右侧，验证词级边界框生效
            self.assertGreater(hit_cancel[0]["center"][0], hit_ok[0]["center"][0] + 20)
        finally:
            worker.close()


class DesktopHelperP0GuardTests(unittest.TestCase):
    def setUp(self):
        self.engine = DH.DesktopHelperEngine()
        self.addCleanup(self.engine.close)

    def test_window_resize_rejects_stale_snapshot_click(self):
        self.engine._snapshots["sv_0001"] = {
            "hwnd": 12345,
            "controls": {},
            "windowBounds": [100, 100, 800, 600],
            "windowSize": [800, 600],
            "frameHash": "0" * 64,
            "ocrLines": [],
        }
        with patch.object(DH, "_window_rect", return_value=[100, 100, 960, 720]):
            err = self.engine._check_snapshot_size_guard(12345, "sv_0001")
            self.assertIsNotNone(err)
            self.assertEqual(err["errorCode"], "window_resized")
            self.assertTrue(err["staleSnapshot"])
            self.assertEqual(err["previousSize"], [800, 600])
            self.assertEqual(err["currentSize"], [960, 720])

        with patch.object(DH, "_window_rect", return_value=[120, 140, 802, 599]):
            self.assertIsNone(self.engine._check_snapshot_size_guard(12345, "sv_0001"))

    @unittest.skipUnless(sys.platform == "win32", "Windows helper guard test")
    def test_click_text_tracks_live_position_and_handles_ambiguity(self):
        fake_lines = [
            {"id": "ocr_0", "text": "兴师启动(20)", "bounds": [20, 140, 120, 22], "center": [80, 151], "words": []},
            {"id": "ocr_1", "text": "消息提醒", "bounds": [20, 190, 90, 22], "center": [65, 201], "words": []},
            {"id": "ocr_2", "text": "消息提醒", "bounds": [20, 260, 90, 22], "center": [65, 271], "words": []},
        ]
        fake_cap = dict(ok=True, origWidth=500, origHeight=400, cropOrigin=[0, 0], _orig_png=b"fake")
        clicked_calls = []

        def fake_act_input(**kwargs):
            clicked_calls.append(kwargs)
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=1, totalSteps=1, cursorRestored=True)

        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[300, 200, 500, 400]), \
             patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)), \
             patch.object(self.engine._ocr, "recognize_png", return_value=dict(ok=True, elapsedMs=18, lines=fake_lines)), \
             patch.object(self.engine, "act_input", side_effect=fake_act_input):

            # 1. 唯一命中：实时点击中心 (80, 151)，并携带还原鼠标标志
            r1 = self.engine.act_click_text(hwnd=999, text="兴师启动 (20)")
            self.assertTrue(r1["ok"], r1)
            self.assertEqual(r1["status"], "clicked_live_text")
            self.assertEqual(r1["relativeCenter"], [80, 151])
            self.assertEqual(r1["pointerXY"], [380, 351])
            self.assertEqual(clicked_calls[-1]["steps"], [{"action": "click_at", "x": 80, "y": 151}])
            self.assertTrue(clicked_calls[-1]["restore_cursor"])

            # 2. 多处重名且未指明 occurrence -> 拒绝盲点并返回候选
            r2 = self.engine.act_click_text(hwnd=999, text="消息提醒")
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["errorCode"], "text_ambiguous")
            self.assertEqual(len(r2["candidates"]), 2)
            self.assertEqual(len(clicked_calls), 1)

            # 3. 明确传 occurrence=1 -> 命中第二处 (65, 271)
            r3 = self.engine.act_click_text(hwnd=999, text="消息提醒", occurrence=1)
            self.assertTrue(r3["ok"], r3)
            self.assertEqual(r3["relativeCenter"], [65, 271])

            # 4. 画面已无该文字 -> 拒点并给出当前可见样本
            r4 = self.engine.act_click_text(hwnd=999, text="不存在的群聊")
            self.assertFalse(r4["ok"])
            self.assertEqual(r4["errorCode"], "text_not_found")
            self.assertIn("兴师启动(20)", r4["visibleSample"])

    @unittest.skipUnless(sys.platform == "win32", "Windows helper scroll_read test")
    def test_scroll_read_stops_at_boundary_and_deduplicates(self):
        frames = [
            (dict(ok=True, frameHash="a" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=600, h=500), _orig_png=b"p0"),
             [{"text": "消息3"}, {"text": "消息4"}]),
            (dict(ok=True, frameHash="b" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=600, h=500), _orig_png=b"p1"),
             [{"text": "消息1"}, {"text": "消息2"}, {"text": "消息3"}]),
            (dict(ok=True, frameHash="b" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=600, h=500), _orig_png=b"p2"),
             [{"text": "消息1"}, {"text": "消息2"}, {"text": "消息3"}]),
        ]
        idx = {"n": 0}

        def next_cap(*args, **kwargs):
            i = min(idx["n"], len(frames) - 1)
            idx["n"] += 1
            return dict(frames[i][0])

        ocr_idx = {"n": 0}

        def next_ocr(*args, **kwargs):
            i = min(ocr_idx["n"], len(frames) - 1)
            ocr_idx["n"] += 1
            return dict(ok=True, lines=frames[i][1])

        scroll_calls = []

        def fake_scroll(**kwargs):
            scroll_calls.append(kwargs)
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=2, totalSteps=2)

        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 600, 500]), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=next_cap), \
             patch.object(self.engine._ocr, "recognize_png", side_effect=next_ocr), \
             patch.object(self.engine, "act_input", side_effect=fake_scroll):
            res = self.engine.act_scroll_read(hwnd=999, direction="up", pages=4)
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["reachedBoundary"])
            self.assertEqual(res["stitchedText"], "消息1\n消息2\n消息3\n消息4")
            self.assertEqual(res["totalUniqueLines"], 4)
            self.assertEqual(len(scroll_calls), 2)
            self.assertIn("表情包", res["visualOnlyNotice"])


class DesktopToolsPermissionRoutingTests(unittest.TestCase):
    def test_click_text_and_scroll_read_require_host_input_permission(self):
        class _FakeHost(DB.DesktopBackend):
            name = "fake_p0_host"
            isolated_input = False

            def __init__(self):
                self.calls = []

            def owns_target(self, target_id: str) -> bool:
                return target_id.startswith("p0win:")

            def act(self, target_id: str, **kwargs):
                self.calls.append((target_id, kwargs))
                return dict(ok=True, status="clicked_live_text", inputOccupied=True)

        class _DummySession:
            def __init__(self, d):
                self.dir = d
                self.run_id = "r1"
                self.task_input = {"id": "t1"}
                self.provider = None
                self.executor_core = None

        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "runs" / "conv_p0"
            sdir.mkdir(parents=True)
            backend = _FakeHost()
            DB.register_backend("fake_p0_host", backend)
            self.addCleanup(DB.unregister_backend, "fake_p0_host")

            reg = TOOLS.Registry()
            DT.install(_DummySession(sdir), Path(td), reg)
            auth_kinds = []

            def fake_auth(payload, **kwargs):
                auth_kinds.append(payload.get("kind"))

            with patch.object(PERM, "authorize", side_effect=fake_auth):
                tool = reg.get("desktop_act")
                r1 = tool.fn(target_id="p0win:1", action="click_text", text="兴师启动")
                self.assertTrue(r1["ok"], r1)
                r2 = tool.fn(target_id="p0win:1", action="scroll_read", direction="up", pages=2)
                self.assertTrue(r2["ok"], r2)
                self.assertEqual(auth_kinds, ["desktop-host-input", "desktop-host-input"])
                self.assertEqual(backend.calls[0][1]["action"], "click_text")
                self.assertTrue(backend.calls[0][1]["restore_cursor"])
                self.assertEqual(backend.calls[1][1]["action"], "scroll_read")
                self.assertEqual(backend.calls[1][1]["pages"], 2)


if __name__ == "__main__":
    unittest.main()
