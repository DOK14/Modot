"""Batch 2 (Computer Use P1) 专项单元测试（纯内存/Mock，不触碰真实桌面窗口与键鼠）：

覆盖：
1. 未展开媒体/文件/卡片/撤回消息的结构化检测与去重（desktop_ocr.detect_unexpanded_items）
2. UIA 控件树去重、零面积/越界/空容器裁剪与连续重排（desktop_helper._dedupe_and_prune_controls）
3. scroll_read 诚实边界判定（scrollNoEffect 不误报 reachedBoundary）、PageUp/PageDown 兜底与单次焦点归还
4. act_input 发送键盘前严格前台核验（target_not_focused 零按键泄漏）、scroll_at 遮挡拦截与分步平滑滚轮
5. desktop_list_targets 空查询隐私裁剪与 desktop 意图预加载扩展
"""

import io
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (
    desktop_helper as DH,
    desktop_ocr as OCR,
    desktop_tools as DT,
    executor_core as EC,
)


def _make_solid_png(rgb: tuple[int, int, int], size: tuple[int, int] = (64, 64)) -> bytes:
    from PIL import Image
    img = Image.new("RGB", size, rgb)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_striped_png(shift: int, size: tuple[int, int] = (64, 64)) -> bytes:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", size, (240, 240, 240))
    draw = ImageDraw.Draw(img)
    for y in range(0, size[1], 12):
        yy = (y + shift) % size[1]
        draw.rectangle([4, yy, size[0] - 4, min(size[1] - 1, yy + 5)], fill=(25, 25, 25))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _FakeOcr:
    def __init__(self, pages):
        self._pages = list(pages)
        self._idx = 0

    def recognize_png(self, png_bytes, *, offset_xy=(0, 0), scale=1.0, max_lines=260):
        idx = min(self._idx, len(self._pages) - 1)
        self._idx += 1
        return {"ok": True, "lang": "zh-Hans-CN", "elapsedMs": 12, "lines": self._pages[idx]}


class TestUnexpandedItemDetection(unittest.TestCase):
    def test_detects_files_media_cards_recalled_and_skips_urls_and_window_titles(self):
        ocr_lines = [
            {"id": "ocr_0", "text": "2026Q4_归档资料.zip 12.4MB", "bounds": [20, 40, 200, 22], "center": [120, 51]},
            {"id": "ocr_1", "text": "[动画表情]", "bounds": [20, 80, 90, 22], "center": [65, 91]},
            {"id": "ocr_2", "text": "直播中 · 产品发布会", "bounds": [20, 120, 180, 24], "center": [110, 132]},
            {"id": "ocr_3", "text": "张三 撤回了一条消息", "bounds": [20, 160, 160, 20], "center": [100, 170]},
            {"id": "ocr_4", "text": "参考链接 https://example.com/manual.pdf", "bounds": [20, 200, 280, 20], "center": [160, 210]},
            # 重复项应自动去重
            {"id": "ocr_5", "text": "[动画表情]", "bounds": [20, 240, 90, 22], "center": [65, 251]},
        ]
        controls = [
            # Window 角色带 .exe / .pdf 不应误判为聊天未展开文件
            {"role": "Window", "name": "报销明细.pdf - Chrome", "bounds": [0, 0, 1000, 700], "offscreen": False},
            {"role": "ListItem", "name": "[文件] 报价单.xlsx", "bounds": [30, 300, 210, 36], "offscreen": False},
            {"role": "ListItem", "name": "[图片]", "bounds": [30, 350, 100, 30], "offscreen": True},
        ]

        items = OCR.detect_unexpanded_items(ocr_lines, controls=controls)
        kinds = {(it["kind"], it["marker"]) for it in items}
        self.assertIn(("file", "2026Q4_归档资料.zip"), kinds)
        self.assertIn(("media", "[动画表情]"), kinds)
        self.assertIn(("card", "直播中"), kinds)
        self.assertIn(("recalled", "撤回了一条消息"), kinds)
        self.assertIn(("file", "[文件]"), kinds)
        # URL、Window 标题与 offscreen 控件都不应进入结果
        self.assertFalse(any("manual.pdf" in it["label"] for it in items))
        self.assertFalse(any("报销明细.pdf" in it["label"] for it in items))
        self.assertFalse(any(it["label"] == "[图片]" for it in items))
        # 去重后只有 5 条，且全部 opened=False
        self.assertEqual(len(items), 5)
        self.assertTrue(all(it["opened"] is False for it in items))

    def test_excludes_toolbar_voice_button_accepts_ocr_brackets_and_normalizes_coords(self):
        ocr_lines = [
            {"id": "ocr_0", "text": "〔图片〕群内请勿刷屏", "bounds": [1400, 150, 220, 22], "center": [1510, 161]},
            {"id": "ocr_1", "text": "（动画表情〕", "bounds": [420, 300, 90, 22], "center": [465, 311]},
            {"id": "ocr_2", "text": "[ QQ 小程序]只有懂的人才懂", "bounds": [90, 420, 180, 22], "center": [180, 431]},
            {"id": "ocr_3", "text": "S QQ 小程序", "bounds": [450, 520, 110, 20], "center": [505, 530]},
        ]
        controls = [
            # QQ 输入框工具栏的「语音消息」按钮（48x48 Button）绝不能误报为收到的未展开媒体
            {"role": "Button", "name": "语音消息", "bounds": [884, 989, 48, 48], "offscreen": False},
            {"role": "Button", "name": "图片", "bounds": [836, 989, 48, 48], "offscreen": False},
            # 但列表里明确带文件名/方括号标签的项应保留，且经 window_origin 转为窗口相对坐标
            {"role": "ListItem", "name": "设计稿_final.zip", "bounds": [624, 512, 200, 36], "offscreen": False},
        ]
        items = OCR.detect_unexpanded_items(ocr_lines, controls=controls, window_origin=(224, 212))
        labels = [it["label"] for it in items]
        self.assertFalse(any("语音消息" in lbl for lbl in labels))
        self.assertTrue(any("〔图片〕" in lbl for lbl in labels))
        self.assertTrue(any("（动画表情〕" in lbl for lbl in labels))
        self.assertTrue(any("QQ 小程序" in lbl and it["kind"] == "card" for it, lbl in zip(items, labels)))
        self.assertTrue(any("[ QQ 小程序]" in lbl and it["kind"] == "card" for it, lbl in zip(items, labels)))
        zip_item = next(it for it in items if "设计稿_final.zip" in it["label"])
        self.assertEqual(zip_item["bounds"], [400, 300, 200, 36])
        self.assertEqual(zip_item["center"], [500, 318])

    def test_ocr_scroll_moved_rejects_gif_jitter_and_detects_shift_or_new_lines(self):
        base = [
            {"text": "张三：下午三点开会", "bounds": [380, 200, 220, 20]},
            {"text": "李四：收到，准时参加", "bounds": [380, 250, 220, 20]},
            {"text": "0", "bounds": [100, 120, 10, 12]},  # 头像/红点单字噪音
        ]
        gif_jitter = [
            {"text": "张三：下午三点开会", "bounds": [380, 202, 220, 20]},
            {"text": "李四：收到，准时参加", "bounds": [380, 251, 220, 20]},
            {"text": "e", "bounds": [100, 120, 10, 12]},
        ]
        y_shifted = [
            {"text": "张三：下午三点开会", "bounds": [380, 310, 220, 20]},
            {"text": "李四：收到，准时参加", "bounds": [380, 360, 220, 20]},
        ]
        new_lines = [
            {"text": "王五：会议室已订好", "bounds": [380, 150, 220, 20]},
            {"text": "张三：下午三点开会", "bounds": [380, 260, 220, 20]},
        ]
        self.assertIs(OCR.ocr_scroll_moved(base, gif_jitter), False)
        self.assertIs(OCR.ocr_scroll_moved(base, y_shifted), True)
        self.assertIs(OCR.ocr_scroll_moved(base, new_lines), True)


class TestUiaControlDedupeAndPruning(unittest.TestCase):
    def test_dedupes_runtime_id_and_signature_and_prunes_noise(self):
        raw = [
            {"elementId": "el_0", "role": "Window", "name": "QQ", "aid": "", "bounds": [100, 100, 900, 700], "patterns": []},
            # 重复的空容器（无 name/aid/value/patterns）应被裁剪
            {"elementId": "el_1", "role": "Pane", "name": "", "aid": "", "bounds": [100, 100, 900, 700], "patterns": []},
            # 零面积按钮应被裁剪
            {"elementId": "el_2", "role": "Button", "name": "隐藏菜单", "aid": "", "bounds": [120, 120, 0, 20], "patterns": ["Invoke"]},
            # 完全越界按钮应被裁剪
            {"elementId": "el_3", "role": "Button", "name": "屏外节点", "aid": "", "bounds": [2000, 2000, 80, 30], "patterns": ["Invoke"]},
            # 相同 (role, name, bounds) 但第二条带 Invoke -> 去重且保留带 Invoke 的那条
            {"elementId": "el_4", "role": "Button", "name": "发送", "aid": "send", "bounds": [820, 740, 60, 28], "patterns": []},
            {"elementId": "el_5", "role": "Button", "name": "发送", "aid": "send", "bounds": [820, 740, 60, 28], "patterns": ["Invoke"]},
            # 相同 runtimeId 重复项应去重
            {"elementId": "el_6", "role": "Edit", "name": "搜索", "aid": "search", "bounds": [140, 130, 180, 28], "patterns": ["Value"], "runtimeId": [42, 1001]},
            {"elementId": "el_7", "role": "Edit", "name": "搜索", "aid": "search", "bounds": [140, 130, 180, 28], "patterns": ["Value"], "runtimeId": [42, 1001]},
        ]
        kept, pruned = DH._dedupe_and_prune_controls(raw, [100, 100, 900, 700], max_nodes=160)
        self.assertEqual([c["name"] for c in kept], ["QQ", "发送", "搜索"])
        self.assertEqual([c["elementId"] for c in kept], ["el_0", "el_1", "el_2"])
        self.assertEqual(kept[1]["patterns"], ["Invoke"])
        self.assertEqual(pruned, 5)

    def test_prunes_unnamed_aid_groups_and_same_bounds_wrappers(self):
        raw = [
            {"elementId": "el_0", "role": "Window", "name": "QQ", "aid": "", "bounds": [0, 0, 1600, 1000], "patterns": []},
            # 无名无 pattern 但带 DOM id 的空壳 Group -> 裁掉
            {"elementId": "el_1", "role": "Group", "name": "", "aid": "id-func-bar-expression", "bounds": [400, 800, 36, 36], "patterns": []},
            # 无名但带 Invoke 的同框套壳 Group，与下方真实命名 Button 同坐标 -> 折叠掉外层空壳
            {"elementId": "el_2", "role": "Group", "name": "", "aid": "wrap-btn", "bounds": [400, 800, 36, 36], "patterns": ["Invoke"]},
            {"elementId": "el_3", "role": "Button", "name": "表情", "aid": "btn-emoji", "bounds": [400, 800, 36, 36], "patterns": ["Invoke"]},
        ]
        kept, pruned = DH._dedupe_and_prune_controls(raw, [0, 0, 1600, 1000], max_nodes=160)
        self.assertEqual([c["name"] for c in kept], ["QQ", "表情"])
        self.assertEqual(pruned, 2)


class TestScrollReadHonestBoundaryAndFallback(unittest.TestCase):
    def _make_engine(self, ocr_pages):
        eng = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        eng._ocr = _FakeOcr(ocr_pages)
        eng._bg_wheel_supported_keys = set()
        eng._coop = MagicMock()
        eng._coop.is_escape_pressed.return_value = False
        eng._hud = None
        eng._show_background_hud = MagicMock()
        eng._emit_coop_released = MagicMock()
        eng._emit_coop_status = MagicMock()
        return eng

    def _cap(self, png: bytes) -> dict:
        return {
            "ok": True,
            "frameHash": OCR.compute_frame_hash(png),
            "_orig_png": png,
            "cropOrigin": [0, 0],
            "windowBounds": {"x": 0, "y": 0, "w": 800, "h": 600},
        }

    def test_scroll_no_effect_does_not_falsely_report_reached_boundary(self):
        static_png = _make_striped_png(0)
        eng = self._make_engine([
            [{"id": "ocr_0", "text": "旧消息 A", "bounds": [10, 10, 80, 20], "center": [50, 20]}],
        ])
        eng._capture_single_window_png = MagicMock(side_effect=lambda *a, **kw: self._cap(static_png))
        act_calls = []

        def fake_act_input(**kw):
            act_calls.append(kw)
            return {"ok": True, "yieldCount": 0, "idleWaitMs": 0, "borrowDurationMs": 10}

        eng.act_input = fake_act_input

        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.IsIconic.return_value = False
        fake_u32.GetForegroundWindow.return_value = 999

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]),
            patch.object(DH, "_window_class", return_value="Chrome_WidgetWin_1"),
            patch.object(DH, "_window_title", return_value="QQ"),
            patch.object(DH._COOP, "restore_foreground_window", return_value=True) as mock_restore,
        ):
            res = eng.act_scroll_read(
                hwnd=1234,
                direction="up",
                pages=3,
                settle_ms=80,
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                try_background_wheel=False,
                try_keyboard_fallback=True,
            )

        self.assertTrue(res["ok"])
        self.assertFalse(res["screenChanged"])
        self.assertFalse(res["scrollEffective"])
        self.assertTrue(res.get("scrollNoEffect"))
        self.assertFalse(res["reachedBoundary"])
        self.assertIn("无法区分", res.get("scrollNotice", ""))
        # 先发 scroll_at，再兜底尝试一次 pageup，且循环内均传 restore_focus=False、check_occlusion=True
        self.assertEqual([c["steps"][0]["action"] for c in act_calls], ["scroll_at", "keypress"])
        self.assertEqual(act_calls[1]["steps"][0]["key"], "pageup")
        self.assertTrue(all(c["restore_focus"] is False for c in act_calls))
        self.assertTrue(all(c["check_occlusion"] is True for c in act_calls))
        # 循环结束后在 finally 中统一归还前台一次
        mock_restore.assert_called_once()

    def test_keyboard_pageup_fallback_recovers_when_wheel_ignored(self):
        p0 = _make_striped_png(0)
        p1 = _make_striped_png(5)
        p2 = _make_striped_png(9)
        # 顺序：step0(p0) -> wheel后step1(p0未动) -> pageup兜底(p1动了!) -> step2(p2动了!) -> step3(p2到达真边界!)
        frames = [p0, p0, p1, p2, p2]
        eng = self._make_engine([
            [{"id": "ocr_0", "text": "消息 3", "bounds": [10, 40, 80, 20], "center": [50, 50]}],
            [
                {"id": "ocr_0", "text": "消息 2", "bounds": [10, 10, 80, 20], "center": [50, 20]},
                {"id": "ocr_1", "text": "合同附件.zip", "bounds": [10, 35, 120, 20], "center": [70, 45]},
                {"id": "ocr_2", "text": "消息 3", "bounds": [10, 60, 80, 20], "center": [50, 70]},
            ],
            [
                {"id": "ocr_0", "text": "消息 1", "bounds": [10, 10, 80, 20], "center": [50, 20]},
                {"id": "ocr_1", "text": "消息 2", "bounds": [10, 40, 80, 20], "center": [50, 50]},
            ],
        ])
        cap_idx = [0]

        def next_cap(*a, **kw):
            png = frames[min(cap_idx[0], len(frames) - 1)]
            cap_idx[0] += 1
            return self._cap(png)

        eng._capture_single_window_png = next_cap
        steps_seen = []

        def fake_act_input(**kw):
            steps_seen.append(kw["steps"][0])
            return {"ok": True, "yieldCount": 0, "idleWaitMs": 0, "borrowDurationMs": 10}

        eng.act_input = fake_act_input

        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.IsIconic.return_value = False
        fake_u32.GetForegroundWindow.return_value = 999

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]),
            patch.object(DH, "_window_class", return_value="Chrome_WidgetWin_1"),
            patch.object(DH, "_window_title", return_value="QQ"),
            patch.object(DH._COOP, "restore_foreground_window", return_value=True),
        ):
            res = eng.act_scroll_read(
                hwnd=1234,
                direction="up",
                pages=3,
                settle_ms=80,
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                try_background_wheel=False,
                try_keyboard_fallback=True,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["scrollMethod"], "keyboard_page")
        self.assertTrue(res["screenChanged"])
        self.assertTrue(res["scrollEffective"])
        self.assertNotIn("scrollNoEffect", res)
        self.assertTrue(res["reachedBoundary"])
        self.assertIn("消息 1", res["stitchedText"])
        self.assertIn("消息 3", res["stitchedText"])
        # 滚动过程中出现的未展开压缩包被结构化标出
        self.assertTrue(any(it["marker"] == "合同附件.zip" and it["opened"] is False for it in res.get("unexpandedItems", [])))
        # 第 1 次走 scroll_at，随后切到 keyboard_page 走 pageup
        self.assertEqual(steps_seen[0]["action"], "scroll_at")
        self.assertEqual(steps_seen[1]["action"], "keypress")
        self.assertEqual(steps_seen[2]["action"], "keypress")

    def test_gif_animation_does_not_fool_background_wheel_or_poison_cache(self):
        # 模拟 QQNT 聊天区有动图表情包：后台滚轮根本没动列表，仅动图帧改变像素；
        # 必须通过 OCR 位移复核识破动图、绝不污染缓存，并顺利降级到 flash_borrow 翻出真实历史消息！
        gif_a = _make_striped_png(0)
        gif_b = _make_striped_png(4)  # 仅动图像素变化，OCR 文字和坐标不变
        scrolled_1 = _make_striped_png(8)
        scrolled_2 = _make_striped_png(8)
        frames = [gif_a, gif_b, scrolled_1, scrolled_2]
        cap_idx = [0]

        def next_cap(*a, **kw):
            png = frames[min(cap_idx[0], len(frames) - 1)]
            cap_idx[0] += 1
            return self._cap(png)

        same_chat = [
            {"id": "ocr_0", "text": "张三：刚才那段代码有 Bug", "bounds": [380, 220, 260, 22], "center": [510, 231]},
            {"id": "ocr_1", "text": "李四：我马上复现看看", "bounds": [380, 270, 220, 22], "center": [490, 281]},
        ]
        earlier_chat = [
            {"id": "ocr_0", "text": "王五：昨晚发布的版本日志在这里", "bounds": [380, 160, 280, 22], "center": [520, 171]},
            {"id": "ocr_1", "text": "张三：刚才那段代码有 Bug", "bounds": [380, 340, 260, 22], "center": [510, 351]},
        ]
        eng = self._make_engine([same_chat, same_chat, earlier_chat, earlier_chat])
        eng._capture_single_window_png = next_cap
        eng._snapshots = {
            "sv_0001": {
                "hwnd": 1234,
                "controls": {
                    "el_51": {"elementId": "el_51", "role": "Pane", "name": "消息列表", "bounds": [584, 357, 1000, 600]},
                },
            }
        }
        host_steps = []

        def fake_act_input(**kw):
            host_steps.append(kw["steps"][0])
            return {"ok": True, "yieldCount": 0, "idleWaitMs": 0, "borrowDurationMs": 25}

        eng.act_input = fake_act_input
        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.IsIconic.return_value = False
        fake_u32.GetForegroundWindow.return_value = 999

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_window_rect", return_value=[224, 212, 1670, 1091]),
            patch.object(DH, "_window_class", return_value="Chrome_WidgetWin_1"),
            patch.object(DH, "_window_title", return_value="QQ"),
            patch.object(DH._COOP, "send_background_wheel", return_value=True),
            patch.object(DH._COOP, "restore_foreground_window", return_value=True),
        ):
            res = eng.act_scroll_read(
                hwnd=1234,
                direction="up",
                pages=2,
                element_id="el_51",
                snapshot_version="sv_0001",
                settle_ms=80,
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                try_background_wheel=True,
                try_keyboard_fallback=True,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["resolvedRegionBounds"], [360, 145, 1000, 600])
        self.assertEqual(res["elementBounds"], [584, 357, 1000, 600])
        self.assertEqual(res["scrollMethod"], "flash_borrow")
        self.assertEqual(res["attemptedScrollMethods"], ["background_wheel", "flash_borrow"])
        self.assertTrue(res["screenChanged"])
        self.assertTrue(res["scrollEffective"])
        self.assertTrue(res["reachedBoundary"])
        self.assertIn("王五：昨晚发布的版本日志在这里", res["stitchedText"])
        # 缓存绝不被 Chromium 动图污染
        self.assertEqual(len(eng._bg_wheel_supported_keys), 0)
        self.assertGreaterEqual(len(host_steps), 1)

    def test_2d_scroll_buckets_and_hard_no_effect_boundary_invariant(self):
        # 验证中间聊天区、右上群公告、右下成员栏分属不同桶
        self.assertEqual(DH.DesktopHelperEngine._scroll_region_bucket([360, 145, 1000, 600], 1670, 1091), "center_top")
        self.assertEqual(DH.DesktopHelperEngine._scroll_region_bucket([1410, 150, 240, 220], 1670, 1091), "right_top")
        self.assertEqual(DH.DesktopHelperEngine._scroll_region_bucket([1410, 495, 240, 560], 1670, 1091), "right_bottom")
        self.assertEqual(DH.DesktopHelperEngine._scroll_region_bucket([20, 150, 300, 800], 1670, 1091), "left_bottom")

        # 即便原生非 Chromium 窗口命中 known_bg_wheel_key 短路，只要本轮未翻动，reachedBoundary 也必须为 False
        static_png = _make_striped_png(0)
        eng = self._make_engine([
            [
                {"id": "ocr_0", "text": "静态文本一", "bounds": [10, 10, 100, 20], "center": [60, 20]},
                {"id": "ocr_1", "text": "静态文本二", "bounds": [10, 40, 100, 20], "center": [60, 50]},
            ],
        ])
        eng._capture_single_window_png = MagicMock(side_effect=lambda *a, **kw: self._cap(static_png))
        eng._bg_wheel_supported_keys.add((1234, "right_top", "up"))
        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.IsIconic.return_value = False
        fake_u32.GetForegroundWindow.return_value = 999

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_window_rect", return_value=[0, 0, 1670, 1091]),
            patch.object(DH, "_window_class", return_value="Notepad"),
            patch.object(DH, "_window_title", return_value="记事本"),
            patch.object(DH._COOP, "send_background_wheel", return_value=True),
        ):
            res = eng.act_scroll_read(
                hwnd=1234,
                direction="up",
                pages=2,
                region_bounds=[1410, 150, 240, 220],
                settle_ms=80,
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                try_background_wheel=True,
                try_keyboard_fallback=True,
            )

        self.assertTrue(res["ok"])
        self.assertTrue(res["scrollNoEffect"])
        self.assertFalse(res["reachedBoundary"])
        self.assertEqual(res["scrollMethod"], "none")
        self.assertEqual(res["attemptedScrollMethods"], ["background_wheel"])
        self.assertEqual(res.get("fallbackSkippedReason"), "known_bg_wheel_no_change")
        self.assertIn("后台滚轮", res["scrollNotice"])
        self.assertNotIn("翻页键", res["scrollNotice"])


class TestActInputFocusGuardAndScrollAt(unittest.TestCase):
    def _make_engine(self):
        eng = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        eng._self_elevated = False
        eng._snapshots = {}
        eng._hud = None
        eng._emit_coop_released = MagicMock()
        eng._emit_coop_status = MagicMock()
        eng._check_snapshot_size_guard = MagicMock(return_value=None)
        eng._check_point_occlusion = MagicMock(return_value=None)
        return eng

    def test_type_text_aborts_with_zero_keystrokes_when_target_not_focused(self):
        eng = self._make_engine()
        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.GetWindowThreadProcessId.return_value = 1
        fake_u32.GetForegroundWindow.return_value = 9999  # 焦点在其他窗口
        fake_u32.GetAsyncKeyState.return_value = 0
        fake_u32.GetCursorPos.return_value = False
        fake_u32.SendInput.return_value = 1

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_is_process_elevated", return_value=False),
            patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]),
        ):
            res = eng.act_input(
                hwnd=1234,
                steps=[{"action": "type_text", "text": "绝不能漏到编辑器"}],
                cooperative=False,
                auto_foreground=False,
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "target_not_focused")
        self.assertEqual(res["completedStepIndex"], 0)
        # 零次 SendInput 调用，彻底杜绝误打字到其他窗口
        fake_u32.SendInput.assert_not_called()

    def test_scroll_at_blocked_when_occluded_and_no_auto_foreground(self):
        eng = self._make_engine()
        eng._check_point_occlusion = MagicMock(
            return_value={"ok": False, "errorCode": "target_occluded", "error": "目标点被其他窗口遮挡"}
        )
        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.GetWindowThreadProcessId.return_value = 1
        fake_u32.GetAsyncKeyState.return_value = 0

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_is_process_elevated", return_value=False),
            patch.object(DH, "_window_rect", return_value=[10, 20, 800, 600]),
        ):
            res = eng.act_input(
                hwnd=1234,
                steps=[{"action": "scroll_at", "x": 200, "y": 300, "delta": -480}],
                cooperative=False,
                auto_foreground=False,
                check_occlusion=True,
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "target_occluded")
        eng._check_point_occlusion.assert_called_once_with(1234, 210, 320)
        fake_u32.SendInput.assert_not_called()

    def test_scroll_at_chunks_large_wheel_delta(self):
        eng = self._make_engine()
        wheel_deltas = []

        def fake_send_input(count, inp_ptr, size):
            # 读取 ctypes.byref(INPUT) 内部的 MOUSEINPUT 字段
            inp = inp_ptr._obj
            if inp.type == DH.INPUT_MOUSE and (inp.u.mi.dwFlags & DH.MOUSEEVENTF_WHEEL):
                raw_d = int(inp.u.mi.mouseData)
                if raw_d >= 0x80000000:
                    raw_d -= 0x100000000
                wheel_deltas.append(raw_d)
            return 1

        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = True
        fake_u32.GetWindowThreadProcessId.return_value = 1
        fake_u32.GetForegroundWindow.return_value = 1234
        fake_u32.GetAsyncKeyState.return_value = 0
        fake_u32.GetCursorPos.return_value = False
        fake_u32.GetSystemMetrics.side_effect = lambda idx: {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)
        fake_u32.SendInput.side_effect = fake_send_input

        with (
            patch.object(DH, "IS_WINDOWS", True),
            patch.object(DH, "_user32", fake_u32),
            patch.object(DH, "_is_process_elevated", return_value=False),
            patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]),
        ):
            res = eng.act_input(
                hwnd=1234,
                steps=[{"action": "scroll_at", "x": 200, "y": 300, "delta": 600}],
                cooperative=False,
                auto_foreground=False,
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(wheel_deltas, [120, 120, 120, 120, 120])
        self.assertEqual(sum(wheel_deltas), 600)


class TestEmptyQueryPrivacyTrimmingAndPreload(unittest.TestCase):
    def test_empty_query_trims_background_paths_and_redacts_sensitive_titles(self):
        raw = [
            {
                "targetId": "win:1",
                "backend": "host_desktop",
                "state": "visible",
                "title": "Modot",
                "appName": "electron.exe",
                "processExe": r"C:\Apps\Modot\electron.exe",
                "pid": 1001,
            },
            {
                "targetId": "win:2",
                "backend": "host_desktop",
                "state": "visible_background",
                "title": "私密群聊 - " + ("很长的项目和个人聊天记录标题内容" * 4),
                "appName": "QQ.exe",
                "processExe": r"C:\Users\Alice\AppData\Local\QQ\QQ.exe",
                "pid": 2002,
            },
            {
                "targetId": "win:3",
                "backend": "host_desktop",
                "state": "minimized",
                "title": "1Password - 个人保险库",
                "appName": "1Password.exe",
                "processExe": r"C:\Apps\1Password\1Password.exe",
                "pid": 3003,
                "ambiguityGroup": "dup",
            },
            {
                "targetId": "tab:1",
                "backend": "builtin_browser_cdp",
                "state": "visible",
                "title": "Modot Docs",
                "url": "https://example.com",
            },
        ]

        trimmed, did_trim = DT._trim_empty_query_targets(raw, query="")
        self.assertTrue(did_trim)
        by_id = {it["targetId"]: it for it in trimmed}

        # 前景普通窗口与内置浏览器完整保留
        self.assertEqual(by_id["win:1"]["processExe"], r"C:\Apps\Modot\electron.exe")
        self.assertEqual(by_id["win:1"]["pid"], 1001)
        self.assertEqual(by_id["tab:1"]["url"], "https://example.com")

        # 后台窗口剥离本机路径与 pid，但保留 appName 与 targetId；超长标题被截断
        self.assertNotIn("processExe", by_id["win:2"])
        self.assertNotIn("pid", by_id["win:2"])
        self.assertEqual(by_id["win:2"]["appName"], "QQ.exe")
        self.assertTrue(by_id["win:2"].get("titleTrimmed"))
        self.assertLessEqual(len(by_id["win:2"]["title"]), 60)

        # 敏感窗口脱敏标题并移除 ambiguityGroup
        self.assertEqual(by_id["win:3"]["title"], DT._REDACTED_SENSITIVE_TITLE)
        self.assertTrue(by_id["win:3"]["sensitiveRedacted"])
        self.assertNotIn("processExe", by_id["win:3"])
        self.assertNotIn("ambiguityGroup", by_id["win:3"])

        # 显式 query 查询保留完整元数据
        queried, did_trim_q = DT._trim_empty_query_targets(raw, query="QQ")
        self.assertFalse(did_trim_q)
        q_by_id = {it["targetId"]: it for it in queried}
        self.assertEqual(q_by_id["win:2"]["processExe"], r"C:\Users\Alice\AppData\Local\QQ\QQ.exe")
        self.assertEqual(q_by_id["win:2"]["pid"], 2002)

    def test_desktop_intent_preloading_covers_chat_read_and_web_open_without_false_positives(self):
        groups = {"desktop": {"desktop_list_targets"}, "artifacts": {"generate_image"}}
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我读取 QQ 群最近聊天记录", groups), {"desktop"})
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我翻一下微信里的最新消息", groups), {"desktop"})
        self.assertEqual(EC._infer_preloaded_tool_groups("打开网页看一下 docs.python.org", groups), {"desktop"})
        self.assertEqual(EC._infer_preloaded_tool_groups("看看桌面上开了哪些窗口", groups), {"desktop"})
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我修改 README.md 的拼写", groups), set())


if __name__ == "__main__":
    unittest.main()
