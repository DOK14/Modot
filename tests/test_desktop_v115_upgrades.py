#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot v1.1.5 Computer Use 四大核心升级回归测试：
1. 修复 _try_background_wheel_scroll 的 is_chromium_win NameError；
2. 剪贴板粘贴中文 + 发送前哨兵 Ctrl+A/Ctrl+C 读回核对（不一致/未聚焦拦截回车）+ UTF-16LE 代理对防截断；
3. 右键菜单同帧不还焦点原子连招（同 PID 弹出浮窗捕获 -> OCR 定位 -> 点击「撤回」/ 未命中 Esc 收起）；
4. 自绘长列表真翻页引擎（离散 120 脉冲、OCR 位移自适应校准步长、20 页上限、stop_text/stop_regex 命中即停、懒加载重试、显式 stopReason）；
5. 贴边自适应底色留白防 OCR 切字 + observe_after 降往返 + 坐标 click_at/right_click 原子连招 + 新版 Playbook 规则。
"""
from __future__ import annotations

import ctypes
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_coop as COOP
from loop import desktop_helper as DH
from loop import desktop_ocr as OCR
from loop import desktop_tools as DT
from loop import executor_core as EC
from loop import permissions as PERM
from loop import tools as TOOLS


def _solid_png(color=(30, 30, 30), size=(120, 60)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


class _FakeClipboard:
    """进程内模拟 Windows 剪贴板，验证备份/写入/读回/还原全流程。"""

    def __init__(self, initial: str | None = "用户原本复制的内容") -> None:
        self.value: str | None = initial
        self.writes: list[str] = []

    def get_text(self, user32=None, kernel32=None) -> str | None:
        return self.value

    def set_text(self, text: str, user32=None, kernel32=None) -> bool:
        self.value = text
        self.writes.append(text)
        return True


class DesktopV115UpgradesTests(unittest.TestCase):
    def setUp(self):
        self.engine = DH.DesktopHelperEngine()
        self.addCleanup(self.engine.close)

    def test_01_pad_png_for_ocr_adaptive_border_and_scroll_shift(self):
        dark_png = _solid_png((24, 26, 28), (100, 50))
        padded, pad_px = OCR.pad_png_for_ocr(dark_png, pad_px=16)
        self.assertEqual(pad_px, 16)
        w, h = OCR.png_dimensions(padded)
        self.assertEqual((w, h), (132, 82))
        with Image.open(io.BytesIO(padded)) as im:
            self.assertEqual(im.getpixel((0, 0)), (24, 26, 28))

        light_png = _solid_png((245, 245, 245), (80, 40))
        padded_l, _ = OCR.pad_png_for_ocr(light_png, pad_px=12)
        with Image.open(io.BytesIO(padded_l)) as im:
            self.assertEqual(im.getpixel((0, 0)), (245, 245, 245))

        prev_lines = [
            {"text": "Firenze：金融模型比较多", "bounds": [40, 100, 200, 20]},
            {"text": "Firenze：我感觉deepseek也挺贵的其实", "bounds": [40, 140, 240, 20]},
        ]
        cur_lines = [
            {"text": "Firenze：金融模型比较多", "bounds": [40, 136, 200, 20]},
            {"text": "Firenze：我感觉deepseek也挺贵的其实", "bounds": [40, 176, 240, 20]},
        ]
        shift = OCR.estimate_ocr_scroll_shift(prev_lines, cur_lines)
        self.assertIsNotNone(shift)
        self.assertAlmostEqual(shift, 36.0, places=1)

    @unittest.skipUnless(sys.platform == "win32", "Windows wheel message test")
    def test_02_send_background_wheel_discrete_120_ticks(self):
        posted = []

        class FakeU32:
            def PostMessageW(self, hwnd, msg, wp, lp):
                delta = ctypes.c_short((wp >> 16) & 0xFFFF).value
                posted.append((hwnd, msg, delta))
                return 1

        with patch.object(COOP.time, "sleep", side_effect=lambda _s: None):
            ok = COOP.send_background_wheel(101, 400, 300, 480, user32=FakeU32())
            self.assertTrue(ok)
            self.assertEqual([d for _, _, d in posted], [120, 120, 120, 120])

            posted.clear()
            ok2 = COOP.send_background_wheel(101, 400, 300, -120, user32=FakeU32())
            self.assertTrue(ok2)
            self.assertEqual([d for _, _, d in posted], [-120])

    @unittest.skipUnless(sys.platform == "win32", "Windows helper test")
    def test_03_bg_wheel_scroll_bugfix_no_nameerror(self):
        """修复 desktop_helper.py 第 3002 行 `not is_chromium` NameError -> `not is_chromium_win`。"""
        self.engine._bg_wheel_supported_keys = set()
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, lines=[]))})()
        caps = iter([
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], origWidth=800, origHeight=600, _orig_png=_solid_png((20, 20, 20))),
            dict(ok=True, frameHash="f" * 64, cropOrigin=[0, 0], origWidth=800, origHeight=600, _orig_png=_solid_png((220, 220, 220))),
        ])
        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
             patch.object(DH, "_window_class", return_value="WeChatMainWndForPC"), \
             patch.object(DH, "_window_title", return_value="微信"), \
             patch.object(DH._COOP, "send_background_wheel", return_value=True), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *a, **kw: next(caps)):
            res = self.engine._scroll_background_wheel_verified(hwnd=505, direction="up", delta=480, settle_ms=50)
        self.assertTrue(res["ok"], res)
        self.assertIn((505, "full", "up"), self.engine._bg_wheel_supported_keys)

    @unittest.skipUnless(sys.platform == "win32", "Windows keyboard/clipboard test")
    def test_04_chinese_paste_and_verify_before_enter_guard(self):
        """中文文本默认走剪贴板粘贴并还原原剪贴板；发送前读回核对不一致或未聚焦时必须拦截回车。"""
        self.assertTrue(DH._should_use_paste("那换谷歌的吧，生图能出png", "auto"))
        self.assertFalse(DH._should_use_paste("中", "auto"))
        self.assertTrue(DH._should_use_paste("abc", "paste"))
        self.assertFalse(DH._should_use_paste("那换谷歌的吧", "keys"))
        # 非 BMP emoji 拆为合法 UTF-16LE 代理对
        self.assertEqual(len(DH._utf16_code_units("🚀")), 2)

        def _run_with_simulated_box(box_text_on_copy: str | None, *, expect_text: str):
            clip = _FakeClipboard("原剪贴板内容")
            sent_vks: list[tuple[int, bool]] = []
            ctrl_down = {"v": False}

            def fake_send_input(count, ptr, _size):
                inp = ptr._obj
                if inp.type == DH.INPUT_KEYBOARD:
                    vk = int(inp.u.ki.wVk)
                    up = bool(inp.u.ki.dwFlags & DH.KEYEVENTF_KEYUP)
                    sent_vks.append((vk, up))
                    if vk == DH.VK_MAP["ctrl"]:
                        ctrl_down["v"] = not up
                    elif not up and ctrl_down["v"] and vk == DH.VK_MAP["c"]:
                        # 模拟按下 Ctrl+C 时目标输入框把内容写入剪贴板（None 表示未聚焦未写入）
                        if box_text_on_copy is not None:
                            clip.value = box_text_on_copy
                return count

            fake_u32 = MagicMock()
            fake_u32.IsWindow.return_value = 1
            fake_u32.GetForegroundWindow.return_value = 777
            fake_u32.GetCursorPos.return_value = 1
            fake_u32.SendInput.side_effect = fake_send_input

            steps = [
                {"action": "type_text", "text": expect_text},
                {"action": "verify_input_text", "expected": expect_text},
                {"action": "keypress", "key": "enter"},
            ]
            with patch.object(DH, "_user32", fake_u32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
                 patch.object(DH, "_clipboard_get_text", side_effect=clip.get_text), \
                 patch.object(DH, "_clipboard_set_text", side_effect=clip.set_text):
                res = self.engine.act_input(
                    hwnd=777,
                    steps=steps,
                    relative_to_window=True,
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            return res, clip, sent_vks

        target_msg = "那换谷歌的吧，生图能出png，写论文也没codex那么烧"

        # Case A: 粘贴一致 -> 读回核对通过、取消全选(right)、顺利发回车，且原剪贴板已还原
        res_ok, clip_ok, vks_ok = _run_with_simulated_box(target_msg, expect_text=target_msg)
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(res_ok.get("inputMethodUsed"), "paste")
        self.assertTrue(res_ok.get("inputVerified"))
        self.assertEqual(clip_ok.value, "原剪贴板内容")
        self.assertIn((DH.VK_MAP["enter"], False), vks_ok)
        self.assertIn((DH.VK_MAP["right"], False), vks_ok)

        # Case B: 吃字/串字 -> 拦截回车，绝不发送 Enter
        garbled = "那换谷歌的吧， ，图能出png， ，论文也没codex那么烧"
        res_bad, clip_bad, vks_bad = _run_with_simulated_box(garbled, expect_text=target_msg)
        self.assertFalse(res_bad["ok"])
        self.assertEqual(res_bad["errorCode"], "input_verification_failed")
        self.assertEqual(res_bad["verificationReason"], "text_mismatch")
        self.assertEqual(res_bad["actualText"], garbled)
        self.assertEqual(clip_bad.value, "原剪贴板内容")
        self.assertNotIn((DH.VK_MAP["enter"], False), vks_bad)

        # Case C: 输入框没聚焦（Ctrl+C 未改写哨兵）-> 拦截回车
        res_nf, clip_nf, vks_nf = _run_with_simulated_box(None, expect_text=target_msg)
        self.assertFalse(res_nf["ok"])
        self.assertEqual(res_nf["errorCode"], "input_verification_failed")
        self.assertEqual(res_nf["verificationReason"], "focus_or_copy_failed")
        self.assertIsNone(res_nf["actualText"])
        self.assertEqual(clip_nf.value, "原剪贴板内容")
        self.assertNotIn((DH.VK_MAP["enter"], False), vks_nf)

    @unittest.skipUnless(sys.platform == "win32", "Windows atomic right-click menu test")
    def test_05_atomic_right_click_popup_menu_clicks_before_focus_restore(self):
        """right_click_text + menu_item="撤回" 必须在归还用户前台焦点前，同帧捕获弹出菜单并点击「撤回」。"""
        events: list[str] = []
        mouse_clicks: list[tuple[int, int, int]] = []
        popup_visible = {"open": False}

        def fake_send_input(count, ptr, _size):
            inp = ptr._obj
            if inp.type == DH.INPUT_MOUSE:
                fl = int(inp.u.mi.dwFlags)
                if fl & DH.MOUSEEVENTF_RIGHTDOWN:
                    events.append("right_click")
                    popup_visible["open"] = True
                elif fl & DH.MOUSEEVENTF_LEFTDOWN:
                    events.append("left_click_menu")
                    mouse_clicks.append((int(inp.u.mi.dx), int(inp.u.mi.dy), fl))
            elif inp.type == DH.INPUT_KEYBOARD:
                if int(inp.u.ki.wVk) == 0x1B and not (inp.u.ki.dwFlags & DH.KEYEVENTF_KEYUP):
                    events.append("esc_dismiss")
            return count

        def fake_restore_fg(orig, cur, **_kw):
            events.append(f"restore_fg:{orig}")
            return True

        fake_u32 = MagicMock()
        fake_u32.IsWindow.return_value = 1
        fake_u32.IsIconic.return_value = 0
        fake_u32.GetForegroundWindow.return_value = 200
        fake_u32.GetCursorPos.return_value = 1
        fake_u32.SetCursorPos.return_value = 1
        fake_u32.GetSystemMetrics.side_effect = lambda idx: {76: 0, 77: 0, 78: 1920, 79: 1080}.get(idx, 0)
        fake_u32.SendInput.side_effect = fake_send_input

        def fake_popups(_hwnd):
            return [9991] if popup_visible["open"] else []

        def fake_win_rect(h):
            return [520, 310, 140, 180] if int(h) == 9991 else [100, 100, 900, 700]

        def fake_cap(h, *_a, **_kw):
            return dict(ok=True, origWidth=140, origHeight=180, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")

        def fake_ocr(_png, **_kw):
            if popup_visible["open"]:
                return dict(ok=True, elapsedMs=8, lines=[
                    {"id": "p0", "text": "复制", "bounds": [10, 12, 60, 20], "center": [40, 22], "words": []},
                    {"id": "p1", "text": "撤回", "bounds": [10, 48, 60, 20], "center": [40, 58], "words": []},
                ])
            return dict(ok=True, elapsedMs=8, lines=[
                {"id": "m0", "text": "那换谷歌的吧", "bounds": [300, 200, 140, 24], "center": [370, 212], "words": []},
            ])

        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(fake_ocr)})()
        with patch.object(DH, "_user32", fake_u32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", side_effect=fake_win_rect), \
             patch.object(DH, "_visible_same_pid_popups", side_effect=fake_popups), \
             patch.object(DH._COOP, "restore_foreground_window", side_effect=fake_restore_fg), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=fake_cap):
            res = self.engine.act_click_text(
                hwnd=101,
                action="right_click_text",
                text="那换谷歌的吧",
                menu_item="撤回",
                restore_focus=True,
                check_active_user_input=False,
                enable_physical_brake=False,
                verify_visual_change=False,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "right_clicked_and_selected_menu")
        self.assertTrue(res.get("menuOpened"))
        self.assertEqual(res["clickedMenuItem"]["text"], "撤回")
        # 菜单项中心为弹窗屏幕原点 (520,310) + 相对中心 (40,58) = (560, 368)
        self.assertEqual(res["clickedMenuItem"]["center"], [560, 368])
        # 关键不变量：必须先右键 -> 点菜单 -> 最后才归还焦点！
        self.assertEqual(events[:2], ["right_click", "left_click_menu"])
        self.assertEqual(events[-1], "restore_fg:200")

        # 若目标菜单项不存在（如超时已无「撤回」），必须发 Esc 收起并返回 menu_item_not_found + 可见项列表
        events.clear()
        popup_visible["open"] = False
        with patch.object(DH, "_user32", fake_u32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", side_effect=fake_win_rect), \
             patch.object(DH, "_visible_same_pid_popups", side_effect=fake_popups), \
             patch.object(DH._COOP, "restore_foreground_window", side_effect=fake_restore_fg), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=fake_cap):
            res_miss = self.engine.act_click_text(
                hwnd=101,
                action="right_click_text",
                text="那换谷歌的吧",
                menu_item="置顶消息",
                restore_focus=True,
                check_active_user_input=False,
                enable_physical_brake=False,
                verify_visual_change=False,
            )
        self.assertFalse(res_miss["ok"])
        self.assertEqual(res_miss["errorCode"], "menu_item_not_found")
        self.assertIn("esc_dismiss", events)
        self.assertEqual([m["text"] for m in res_miss["menuItems"]], ["复制", "撤回"])

    @unittest.skipUnless(sys.platform == "win32", "Windows pagination test")
    def test_06_scroll_read_stop_regex_20_pages_and_adaptive_calibration(self):
        """act_scroll_read 支持超过 6 页、首步小位移自动校准滚轮步长、匹配 stop_regex 即停并输出显式 stopReason。"""
        # 构造 9 页：第 0 -> 1 页仅挪动 36px（< 28% * 600），触发自适应步长放大；第 8 页出现 "10:35" 命中 stop_regex
        pages_lines = [
            [{"text": "最新消息0", "bounds": [40, 100, 160, 20]}, {"text": "公共锚点", "bounds": [40, 140, 160, 20]}],
            [{"text": "历史页1", "bounds": [40, 100, 160, 20]}, {"text": "公共锚点", "bounds": [40, 176, 160, 20]}],
            [{"text": "历史页2", "bounds": [40, 100, 160, 20]}],
            [{"text": "历史页3", "bounds": [40, 100, 160, 20]}],
            [{"text": "历史页4", "bounds": [40, 100, 160, 20]}],
            [{"text": "历史页5", "bounds": [40, 100, 160, 20]}],
            [{"text": "历史页6", "bounds": [40, 100, 160, 20]}],
            [{"text": "历史页7", "bounds": [40, 100, 160, 20]}],
            [{"text": "10:35", "bounds": [240, 40, 60, 18]}, {"text": "两小时前发言", "bounds": [40, 90, 160, 20]}],
        ]
        cap_idx = {"n": 0}
        ocr_idx = {"n": 0}
        deltas_sent: list[int] = []

        def fake_cap(*_a, **_kw):
            i = min(cap_idx["n"], len(pages_lines) - 1)
            cap_idx["n"] += 1
            return dict(
                ok=True,
                frameHash=f"{i:064x}",
                cropOrigin=[0, 0],
                windowBounds=dict(x=0, y=0, w=800, h=600),
                _orig_png=f"frame-{i}".encode("ascii"),
            )

        def fake_ocr(*_a, **_kw):
            i = min(ocr_idx["n"], len(pages_lines) - 1)
            ocr_idx["n"] += 1
            return dict(ok=True, lines=pages_lines[i])

        def fake_act_input(**kwargs):
            for st in kwargs.get("steps") or []:
                if st.get("action") == "scroll_at":
                    deltas_sent.append(int(st.get("delta") or 0))
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=1, totalSteps=1)

        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
             patch.object(DH, "_window_class", return_value="WeChatMainWndForPC"), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=fake_cap), \
             patch.object(self.engine._ocr, "recognize_png", side_effect=fake_ocr), \
             patch.object(self.engine, "act_input", side_effect=fake_act_input):
            res = self.engine.act_scroll_read(
                hwnd=101,
                direction="up",
                pages=12,
                stop_regex=r"10:\d\d",
                try_background_wheel=False,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["stopReason"], "matched_stop_target")
        self.assertEqual(res["matchedStopLine"], "10:35")
        self.assertEqual(res["pagesProcessed"], 9)
        self.assertIn("两小时前发言", res["stitchedText"])
        # 第 1 次翻页后位移仅 36px，后续 delta 应被自适应放大到 >480（上限 1200）
        self.assertIsNotNone(res.get("calibratedDelta"))
        self.assertGreater(abs(res["calibratedDelta"]), 480)
        self.assertEqual(deltas_sent[0], 480)
        self.assertEqual(deltas_sent[1], res["calibratedDelta"])

        # 非法正则返回清晰错误
        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0):
            bad_re = self.engine.act_scroll_read(hwnd=101, stop_regex="[unclosed")
        self.assertFalse(bad_re["ok"])
        self.assertEqual(bad_re["errorCode"], "invalid_regex")

    def test_07_desktop_tools_observe_after_and_atomic_click_at_and_playbook(self):
        """desktop_act 支持 observe_after 附带原图与 OCR、click_at/right_click 原子连招，且 Playbook 包含新规范。"""
        class _FakeHost(DB.DesktopBackend):
            name = "fake_v115_host"
            isolated_input = False

            def __init__(self):
                self.act_calls = []
                self.obs_calls = []

            def owns_target(self, target_id: str) -> bool:
                return target_id.startswith("v115win:")

            def act(self, target_id: str, **kwargs):
                self.act_calls.append((target_id, kwargs))
                return dict(ok=True, status="completed_by_host_input", inputOccupied=True, title="微信")

            def observe(self, target_id: str, **kwargs):
                self.obs_calls.append((target_id, kwargs))
                return dict(
                    ok=True,
                    snapshotVersion="sv_post_1",
                    title="微信",
                    windowState="visible",
                    ocrText="王于兴师启动\n已撤回一条消息",
                    ocrLineCount=2,
                    image=dict(
                        width=800,
                        height=600,
                        data_url="data:image/png;base64,iVBORw0KGgo=",
                        source=dict(kind="desktop-capture", targetId=target_id, captureMode="window"),
                    ),
                )

        class _DummySession:
            def __init__(self, d):
                self.dir = d
                self.run_id = "r_v115"
                self.task_input = {"id": "t_v115"}
                self.provider = None
                self.executor_core = None

        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td) / "runs" / "conv_v115"
            sdir.mkdir(parents=True)
            backend = _FakeHost()
            DB.register_backend("fake_v115_host", backend)
            self.addCleanup(DB.unregister_backend, "fake_v115_host")
            reg = TOOLS.Registry()
            DT.install(_DummySession(sdir), Path(td), reg)
            act_tool = reg.get("desktop_act")
            self.assertIsNotNone(act_tool)
            # Schema 检查：pages 最大 20，包含全部新参数
            props = act_tool.parameters["properties"]
            self.assertEqual(props["pages"]["maximum"], 20)
            for key in ("input_method", "verify_before_enter", "menu_item", "observe_after", "stop_text", "stop_regex"):
                self.assertIn(key, props)

            with patch.object(PERM, "authorize", return_value=None):
                # 1. click_at + type_text + press_enter + observe_after="window"
                r1 = act_tool.fn(
                    target_id="v115win:1",
                    action="click_at",
                    x=200,
                    y=540,
                    select_all=True,
                    type_text="谷歌的模型还是够爽",
                    press_enter=True,
                    observe_after="window",
                )
                self.assertTrue(r1["ok"], r1)
                steps_sent = backend.act_calls[-1][1]["input_steps"]
                self.assertEqual(
                    [s["action"] for s in steps_sent],
                    ["click_at", "wait_ms", "keypress", "type_text", "wait_ms", "verify_input_text", "keypress"],
                )
                self.assertEqual(steps_sent[5]["expected"], "谷歌的模型还是够爽")
                # 原图已提升至顶层供多模态模型直看，postObservation 保留结构化 OCR
                self.assertIn("image", r1)
                self.assertEqual(r1["postObservation"]["snapshotVersion"], "sv_post_1")
                self.assertIn("已撤回一条消息", r1["postObservation"]["ocrText"])

                # 2. right_click + menu_item="撤回"
                r2 = act_tool.fn(
                    target_id="v115win:1",
                    action="right_click",
                    x=420,
                    y=300,
                    menu_item="撤回",
                )
                self.assertTrue(r2["ok"], r2)
                rc_steps = backend.act_calls[-1][1]["input_steps"]
                self.assertEqual(
                    rc_steps,
                    [
                        {"action": "right_click", "x": 420, "y": 300},
                        {"action": "click_menu_item", "text": "撤回", "exact": False},
                    ],
                )

        # 3. Playbook 校验
        self.assertIn("以原图为准", EC._DESKTOP_PLAYBOOK)
        self.assertIn("verify_before_enter", EC._DESKTOP_PLAYBOOK)
        self.assertIn("menu_item", EC._DESKTOP_PLAYBOOK)
        self.assertIn("stopReason", EC._DESKTOP_PLAYBOOK)
        self.assertIn("草稿", EC._DESKTOP_PLAYBOOK)


if __name__ == "__main__":
    unittest.main()
