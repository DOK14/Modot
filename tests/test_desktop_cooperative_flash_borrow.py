#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot 主桌面「协作式让路 + 原地续跑 + 闪借双还原 + 后台滚轮优先探测」回归测试。"""
from __future__ import annotations

import ctypes
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_coop as COOP
from loop import desktop_helper as DH
from loop import desktop_tools as DT
from loop.desktop_cu import win32_core as WC


class _FakeClock:
    def __init__(self, start_sec: float = 100.0, start_tick_ms: int = 100_000) -> None:
        self.now_sec = start_sec
        self.tick_ms = start_tick_ms
        self.last_input_tick_ms = start_tick_ms - 5000

    def monotonic(self) -> float:
        return self.now_sec

    def sleep(self, sec: float) -> None:
        self.now_sec += sec
        self.tick_ms += int(round(sec * 1000))


class _FakeUser32:
    def __init__(self, clock: _FakeClock) -> None:
        self.clock = clock
        self.async_keys: dict[int, int] = {}
        self.gui_flags: int = 0
        self.menu_owner: int = 0
        self.move_size: int = 0
        self.cursor = [500, 400]
        self.fg_hwnd = 200
        self.valid_windows = {101, 200, 300}
        self.iconic_windows: set[int] = set()
        self.fg_calls: list[int] = []
        self.wheel_posts: list[tuple[int, int, int, int]] = []

    def GetAsyncKeyState(self, vk: int) -> int:
        return int(self.async_keys.get(int(vk), 0))

    def GetLastInputInfo(self, ptr) -> int:
        lii = ctypes.cast(ptr, ctypes.POINTER(COOP.LASTINPUTINFO)).contents
        lii.dwTime = self.clock.last_input_tick_ms & 0xFFFFFFFF
        return 1

    def GetGUIThreadInfo(self, tid: int, ptr) -> int:
        gti = ctypes.cast(ptr, ctypes.POINTER(COOP.GUITHREADINFO)).contents
        gti.flags = self.gui_flags
        gti.hwndMenuOwner = self.menu_owner
        gti.hwndMoveSize = self.move_size
        return 1

    def GetCursorPos(self, ptr) -> int:
        pt = ctypes.cast(ptr, ctypes.POINTER(ctypes.wintypes.POINT)).contents
        pt.x, pt.y = self.cursor[0], self.cursor[1]
        return 1

    def IsWindow(self, hwnd: int) -> int:
        return 1 if int(hwnd) in self.valid_windows else 0

    def IsIconic(self, hwnd: int) -> int:
        return 1 if int(hwnd) in self.iconic_windows else 0

    def GetForegroundWindow(self) -> int:
        return self.fg_hwnd

    def SetForegroundWindow(self, hwnd: int) -> int:
        self.fg_calls.append(int(hwnd))
        self.fg_hwnd = int(hwnd)
        return 1

    def BringWindowToTop(self, hwnd: int) -> int:
        return 1

    def GetWindowThreadProcessId(self, hwnd: int, _pid) -> int:
        return 1000 + int(hwnd)

    def AttachThreadInput(self, _a: int, _b: int, _attach: bool) -> int:
        return 1

    def ScreenToClient(self, hwnd: int, ptr) -> int:
        return 1

    def ChildWindowFromPointEx(self, hwnd: int, pt, flags: int) -> int:
        return 1010 if int(hwnd) == 101 else 0

    def PostMessageW(self, hwnd: int, msg: int, wp: int, lp: int) -> int:
        self.wheel_posts.append((int(hwnd), int(msg), int(wp), int(lp)))
        return 1


class _FakeKernel32:
    def __init__(self, clock: _FakeClock) -> None:
        self.clock = clock

    def GetTickCount(self) -> int:
        return self.clock.tick_ms & 0xFFFFFFFF

    def GetCurrentThreadId(self) -> int:
        return 9999


@unittest.skipUnless(sys.platform == "win32", "Windows cooperative flash-borrow tests")
class CooperativeControllerTests(unittest.TestCase):
    def test_waits_for_idle_gap_and_gui_menu_clear(self):
        clock = _FakeClock()
        u32 = _FakeUser32(clock)
        k32 = _FakeKernel32(clock)
        # 用户刚动过鼠标（距今 100ms），且正打开右键菜单
        clock.last_input_tick_ms = clock.tick_ms - 100
        u32.gui_flags = COOP.GUI_POPUPMENUMODE
        states: list[tuple[str, str]] = []

        orig_sleep = clock.sleep
        ticks = {"n": 0}

        def stepped_sleep(sec: float) -> None:
            orig_sleep(sec)
            ticks["n"] += 1
            # 第 3 拍关闭菜单，之后再等满空闲窗口
            if ticks["n"] == 3:
                u32.gui_flags = 0

        ctrl = COOP.CooperativeInputController(user32=u32, kernel32=k32, clock=clock.monotonic, sleeper=stepped_sleep)
        res = ctrl.wait_for_slot(
            required_idle_ms=450,
            notice_ms=0,
            max_wait_ms=2000,
            poll_sec=0.05,
            on_state=lambda s, l: states.append((s, l)),
            target_title="微信",
        )
        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(res["waitedMs"], 350)
        self.assertEqual(states[0][0], "yielding")
        self.assertIn("菜单", states[0][1])
        self.assertTrue(any("停手" in lbl for _, lbl in states))

    def test_pre_notice_cancelled_immediately_by_escape(self):
        clock = _FakeClock()
        u32 = _FakeUser32(clock)
        k32 = _FakeKernel32(clock)
        states: list[tuple[str, str]] = []
        ticks = {"n": 0}

        def stepped_sleep(sec: float) -> None:
            clock.sleep(sec)
            ticks["n"] += 1
            if ticks["n"] == 2:
                u32.async_keys[COOP._VK_ESCAPE] = 0x8000

        ctrl = COOP.CooperativeInputController(user32=u32, kernel32=k32, clock=clock.monotonic, sleeper=stepped_sleep)
        res = ctrl.wait_for_slot(
            required_idle_ms=450,
            notice_ms=800,
            max_wait_ms=2000,
            poll_sec=0.05,
            on_state=lambda s, l: states.append((s, l)),
            target_title="微信",
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "physical_key_esc")
        self.assertTrue(res["noticed"])
        self.assertEqual(states[0][0], "notice")
        self.assertIn("微信", states[0][1])

    def test_self_synthetic_input_does_not_trigger_false_busy(self):
        clock = _FakeClock()
        u32 = _FakeUser32(clock)
        k32 = _FakeKernel32(clock)
        ctrl = COOP.CooperativeInputController(user32=u32, kernel32=k32, clock=clock.monotonic, sleeper=clock.sleep)
        # 刚完成 Modot 自己的 SendInput，系统 dwTime 刷新成当前 tick，但鼠标仍在归位点
        clock.last_input_tick_ms = clock.tick_ms
        ctrl.mark_synthetic_input_done()
        clock.sleep(0.02)
        self.assertEqual(ctrl.user_busy_reason(450), "")
        # 一旦人类把鼠标滑离原位超过 4px，立刻识别为人类活跃
        u32.cursor = [560, 400]
        self.assertEqual(ctrl.user_busy_reason(450), "recent_input")

    def test_focus_restore_never_fights_third_window(self):
        clock = _FakeClock()
        u32 = _FakeUser32(clock)
        k32 = _FakeKernel32(clock)
        # 原先在 200，闪借切到目标窗 101 -> 应安全归还 200
        u32.fg_hwnd = 101
        self.assertTrue(COOP.restore_foreground_window(200, 101, user32=u32, kernel32=k32))
        self.assertEqual(u32.fg_hwnd, 200)
        # 若用户已主动切去第三个窗口 300 -> 绝不抢回 200
        u32.fg_calls.clear()
        u32.fg_hwnd = 300
        self.assertFalse(COOP.restore_foreground_window(200, 101, user32=u32, kernel32=k32))
        self.assertEqual(u32.fg_calls, [])


@unittest.skipUnless(sys.platform == "win32", "Windows cooperative helper tests")
class CooperativeHelperResumeTests(unittest.TestCase):
    def setUp(self):
        self.clock = _FakeClock()
        self.engine = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        self.engine._self_elevated = False
        self.engine._snapshots = {}
        self.engine._overlay = None
        self.engine._hud = None
        self.engine._cursor = None
        self.u32_coop = _FakeUser32(self.clock)
        self.k32_coop = _FakeKernel32(self.clock)
        self.engine._coop = COOP.CooperativeInputController(
            user32=self.u32_coop,
            kernel32=self.k32_coop,
            clock=self.clock.monotonic,
            sleeper=self.clock.sleep,
        )
        self.enterContext(patch.object(DH, "_is_process_elevated", return_value=False))
        self.enterContext(patch.object(DH, "_window_title", return_value="微信"))
        self.enterContext(patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]))
        self.user = self.enterContext(patch.object(DH, "_user32"))
        # desktop_helper 拆分到 loop/desktop_cu/win32_core 后，同步替换 win32_core._user32 避免遮挡检测穿透到真实宿主机桌面
        self.enterContext(patch.object(WC, "_user32", self.user))
        self.user.IsWindow.return_value = 1
        self.user.IsIconic.return_value = 0
        self.user.GetWindow.return_value = 0
        self.user.GetAsyncKeyState.return_value = 0
        self.user.GetSystemMetrics.return_value = 1200
        self.user.CallNextHookEx.return_value = 0
        self.user.GetMessageW.return_value = 0
        self.user.GetCursorPos.side_effect = self.u32_coop.GetCursorPos
        self.user.GetForegroundWindow.side_effect = self.u32_coop.GetForegroundWindow
        self.user.SetForegroundWindow.side_effect = self.u32_coop.SetForegroundWindow
        self.user.BringWindowToTop.side_effect = self.u32_coop.BringWindowToTop
        self.user.GetWindowThreadProcessId.side_effect = self.u32_coop.GetWindowThreadProcessId
        self.user.AttachThreadInput.side_effect = self.u32_coop.AttachThreadInput
        self.user.ScreenToClient.side_effect = self.u32_coop.ScreenToClient
        self.user.ChildWindowFromPointEx.side_effect = self.u32_coop.ChildWindowFromPointEx
        self.user.PostMessageW.side_effect = self.u32_coop.PostMessageW
        self.hooks: dict[int, object] = {}
        self.user.SetWindowsHookExW.side_effect = self._reg_hook

    def _reg_hook(self, kind, cb, _mod, _tid):
        self.hooks[kind] = cb
        return kind

    def _inject_external(self, kind: str) -> None:
        if kind == "move":
            data = DH.MSLLHOOKSTRUCT()
            data.flags, data.dwExtraInfo = 0, 0
            self.hooks[DH.WH_MOUSE_LL](0, DH.WM_MOUSEMOVE, ctypes.addressof(data))
        else:
            data = DH.KBDLLHOOKSTRUCT()
            data.flags, data.dwExtraInfo = 0, 0
            data.vkCode = 0x1B if kind == "esc" else 0x41
            self.hooks[DH.WH_KEYBOARD_LL](0, DH.WM_KEYDOWN, ctypes.addressof(data))

    def test_yield_on_mouse_move_then_auto_resume_without_cursor_tug(self):
        """用户在第 1 步移动鼠标打断：0 拔河不拽回光标 -> 礼貌等空闲 -> 自动原地续跑并还原焦点与光标。"""
        sent_clicks = []
        interrupted_once = {"done": False}
        set_cursor_calls = []
        self.user.SetCursorPos.side_effect = lambda x, y: (set_cursor_calls.append((x, y)), 1)[1]

        def fake_send(count, inputs, size):
            for pkt in ctypes.cast(inputs, ctypes.POINTER(DH.INPUT))[:count]:
                if pkt.type == DH.INPUT_MOUSE:
                    mi = pkt.u.mi
                    sent_clicks.append(mi.dwFlags)
                    if mi.dwFlags & DH.MOUSEEVENTF_LEFTDOWN:
                        # 模拟点击使目标窗 101 成为前台
                        self.u32_coop.fg_hwnd = 101
                    if not interrupted_once["done"] and (mi.dwFlags & DH.MOUSEEVENTF_MOVE):
                        interrupted_once["done"] = True
                        # 用户在 MOVE 瞬间晃鼠标，尚未按下左键；同时更新系统最后输入时间
                        self.clock.last_input_tick_ms = self.clock.tick_ms
                        self._inject_external("move")
            return count

        self.user.SendInput.side_effect = fake_send
        self.u32_coop.fg_hwnd = 200  # 用户原先在浏览器 200

        with tempfile.TemporaryDirectory() as td:
            status_file = Path(td) / "coop-state.json"
            res = self.engine.act_input(
                hwnd=101,
                steps=[{"action": "click_at", "x": 120, "y": 80}],
                relative_to_window=True,
                restore_cursor=True,
                restore_focus=True,
                cooperative=True,
                notice_ms=0,
                idle_wait_ms=450,
                max_wait_ms=3000,
                status_path=str(status_file),
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["cooperativeMode"])
            self.assertEqual(res["yieldCount"], 1)
            self.assertGreaterEqual(res["idleWaitMs"], 450)
            self.assertTrue(res["cursorRestored"])
            self.assertTrue(res["focusRestored"])
            # 确认被打断那一次没把鼠标拽回去，只在最终续跑成功后还回一次
            self.assertEqual(len(set_cursor_calls), 1)
            self.assertEqual(set_cursor_calls[0], (500, 400))
            # 确认焦点被安全归还给原来的 200
            self.assertEqual(self.u32_coop.fg_hwnd, 200)
            # 完成后伴生状态文件进入短暂的「已完成 · 已还原前台」确认态
            coop_end = COOP.read_coop_status(status_file)
            self.assertIsNotNone(coop_end)
            self.assertEqual(coop_end["stage"], "released")
            self.assertEqual(coop_end["inputOwner"], "user")
            self.assertIn("已完成", coop_end["label"])
            self.assertIn("还原前台", coop_end["label"])
            self.assertIn("expiresAt", coop_end)

    def test_escape_hard_aborts_without_auto_resume(self):
        """按 Esc 永远彻底中止，绝不自动续跑。"""
        def fake_send(count, inputs, size):
            self._inject_external("esc")
            return count

        self.user.SendInput.side_effect = fake_send
        res = self.engine.act_input(
            hwnd=101,
            steps=[{"action": "click_at", "x": 100, "y": 100}],
            cooperative=True,
            notice_ms=0,
        )
        self.assertFalse(res["ok"])
        self.assertTrue(res["reclaimedByUser"])
        self.assertEqual(res["reason"], "physical_key_esc")
        self.assertEqual(res["yieldCount"], 0)

    def test_click_text_retracks_live_ocr_after_cooperative_yield(self):
        """click_text 中途让路后，等用户停手会重新抓帧做实时 OCR，追踪移动后的新坐标。"""
        ocr_calls = {"n": 0}
        positions = [
            [{"id": "o1", "text": "产品讨论群", "bounds": [20, 100, 120, 22], "center": [80, 111], "words": []}],
            [{"id": "o1", "text": "产品讨论群", "bounds": [20, 240, 120, 22], "center": [80, 251], "words": []}],
        ]

        def next_ocr(*_a, **_kw):
            idx = min(ocr_calls["n"], len(positions) - 1)
            ocr_calls["n"] += 1
            return dict(ok=True, elapsedMs=15, lines=positions[idx])

        act_calls = []

        def fake_act_input(**kwargs):
            act_calls.append(kwargs["steps"])
            if len(act_calls) == 1:
                self.clock.last_input_tick_ms = self.clock.tick_ms
                return dict(ok=False, status="reclaimed_by_user", reclaimedByUser=True, reason="physical_mouse_move")
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=1, totalSteps=1, cursorRestored=True, focusRestored=True)

        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(next_ocr)})()
        with patch.object(self.engine, "_capture_single_window_png", return_value=fake_cap), \
             patch.object(self.engine, "act_input", side_effect=fake_act_input):
            res = self.engine.act_click_text(
                hwnd=101,
                text="产品讨论群",
                cooperative=True,
                restore_focus=True,
                notice_ms=0,
                idle_wait_ms=200,
                max_wait_ms=2000,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["yieldCount"], 1)
            self.assertEqual(ocr_calls["n"], 2)
            self.assertEqual(act_calls[0], [{"action": "click_at", "x": 80, "y": 111}])
            self.assertEqual(act_calls[1], [{"action": "click_at", "x": 80, "y": 251}])
            self.assertEqual(res["relativeCenter"], [80, 251])

    def test_scroll_read_prefers_background_wheel_when_frame_changes(self):
        """后台 WM_MOUSEWHEEL 让画面真滚动时，全程 0 次 SendInput、inputOccupied=False。"""
        # 帧序列与各帧对应的 OCR 文本：p0(1) -> bg探针(2) -> p1(2) -> p2(3)，确保 probe_ocr 与分页 OCR 语义一致
        frames = [
            ("1" * 64, b"frame_1"),
            ("2" * 64, b"frame_2"),
            ("2" * 64, b"frame_2"),
            ("3" * 64, b"frame_3"),
            ("3" * 64, b"frame_3"),
        ]
        cap_idx = {"n": 0}

        def next_cap(*_a, **_kw):
            h, raw = frames[min(cap_idx["n"], len(frames) - 1)]
            cap_idx["n"] += 1
            return dict(ok=True, frameHash=h, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=raw)

        ocr_by_frame = {
            b"frame_1": [{"text": "消息3"}, {"text": "消息4"}],
            b"frame_2": [{"text": "消息1"}, {"text": "消息2"}, {"text": "消息3"}],
            b"frame_3": [{"text": "消息0"}, {"text": "消息1"}, {"text": "消息2"}],
        }

        def next_ocr(png_bytes, *_a, **_kw):
            return dict(ok=True, lines=ocr_by_frame.get(png_bytes, []))

        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(next_ocr)})()
        with patch.object(self.engine, "_capture_single_window_png", side_effect=next_cap), \
             patch.object(self.engine, "act_input") as mock_act_input:
            res = self.engine.act_scroll_read(
                hwnd=101,
                direction="up",
                pages=2,
                settle_ms=80,
                cooperative=True,
                try_background_wheel=True,
                notice_ms=0,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["scrollMethod"], "background_wheel")
            self.assertFalse(res["inputOccupied"])
            self.assertEqual(mock_act_input.call_count, 0)
            self.assertGreaterEqual(len(self.u32_coop.wheel_posts), 2)
            self.assertIn("消息0", res["stitchedText"])
            self.assertIn("消息1", res["stitchedText"])

    def test_scroll_read_falls_back_to_flash_borrow_when_bg_wheel_ignored(self):
        """后台 WM_MOUSEWHEEL 无效时自动无缝降级到协作闪借，且不把 wait_ms 锁在鼠标占控期内。"""
        # 帧序列：p0(a) -> bg探针仍为(a，未动) -> 降级闪借后 p1(b) -> 闪借后 p2(b，触顶)
        hashes = ["a" * 64, "a" * 64, "b" * 64, "b" * 64]
        cap_idx = {"n": 0}

        def next_cap(*_a, **_kw):
            h = hashes[min(cap_idx["n"], len(hashes) - 1)]
            cap_idx["n"] += 1
            return dict(ok=True, frameHash=h, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=b"p")

        pages = [[{"text": "下页"}], [{"text": "上页"}]]
        ocr_idx = {"n": 0}

        def next_ocr(*_a, **_kw):
            p = pages[min(ocr_idx["n"], len(pages) - 1)]
            ocr_idx["n"] += 1
            return dict(ok=True, lines=p)

        recorded_steps = []

        def fake_act_input(**kwargs):
            recorded_steps.append(kwargs["steps"])
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, cooperativeMode=True, yieldCount=0, idleWaitMs=0, borrowDurationMs=14)

        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(next_ocr)})()
        with patch.object(self.engine, "_capture_single_window_png", side_effect=next_cap), \
             patch.object(self.engine, "act_input", side_effect=fake_act_input):
            res = self.engine.act_scroll_read(
                hwnd=101,
                direction="up",
                pages=3,
                settle_ms=80,
                cooperative=True,
                try_background_wheel=True,
                notice_ms=0,
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["scrollMethod"], "flash_borrow")
            self.assertTrue(res["inputOccupied"])
            # 协作闪借只发原子 scroll_at，不再把 260ms wait_ms 锁进占控期
            self.assertEqual(len(recorded_steps), 2)
            for steps in recorded_steps:
                self.assertEqual([s["action"] for s in steps], ["scroll_at"])

    def test_coop_status_merges_into_focus_state(self):
        with tempfile.TemporaryDirectory() as td:
            sdir = Path(td)
            COOP.write_coop_status(DT._coop_status_path(sdir), dict(stage="yielding", label="已让出键鼠 · 等你停手继续", targetId="win:65"))
            merged = DT._merge_coop_focus(sdir, dict(active=True, targetId="win:65", stage="preparing", label="旧标签"))
            self.assertEqual(merged["stage"], "yielding")
            self.assertEqual(merged["label"], "已让出键鼠 · 等你停手继续")
            COOP.write_coop_status(DT._coop_status_path(sdir), None)
            after = DT._merge_coop_focus(sdir, dict(active=True, targetId="win:65", stage="acted", label="操作完成"))
            self.assertEqual(after["stage"], "acted")

    def test_occluded_click_refuses_without_touching_mouse(self):
        """目标位置被前置窗口遮挡时，click_text 与 act_input 必须直接拒点、0 碰鼠标，绝不报成功。"""
        from loop import desktop_ocr as OCR
        self.user.WindowFromPoint.return_value = 999
        self.user.GetAncestor.return_value = 999
        fake_lines = [{"id": "o1", "text": "新消息", "bounds": [20, 100, 80, 22], "center": [60, 111], "words": []}]
        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=12, lines=fake_lines))})()
        with patch.object(DH, "_window_title", side_effect=lambda h: "图片查看器" if h == 999 else "微信"), \
             patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)):
            r1 = self.engine.act_click_text(hwnd=101, text="新消息", check_occlusion=True, cooperative=True, notice_ms=0)
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["errorCode"], "target_occluded")
            self.assertTrue(r1["occluded"])
            self.assertEqual(r1["occludedBy"], "图片查看器")
            self.assertFalse(r1["inputOccupied"])
            self.user.SendInput.assert_not_called()

            r2 = self.engine.act_input(
                hwnd=101,
                steps=[{"action": "click_at", "x": 60, "y": 111}],
                check_occlusion=True,
                cooperative=True,
                notice_ms=0,
            )
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["errorCode"], "target_occluded")
            self.assertFalse(r2["inputOccupied"])
            self.user.SendInput.assert_not_called()
            self.assertEqual(OCR.compute_pixel_change_ratio(b"same", b"same"), 0.0)

    def test_click_text_post_click_visual_verification(self):
        """点完核验画面：画面未变时绝不报成功（click_no_effect）；画面真变才返回 ok=True。"""
        import io
        from PIL import Image

        def make_png(color):
            buf = io.BytesIO()
            Image.new("RGB", (120, 80), color).save(buf, format="PNG")
            return buf.getvalue()

        png_dark = make_png((20, 20, 20))
        png_light = make_png((220, 220, 220))
        self.user.WindowFromPoint.return_value = 101
        self.user.GetAncestor.return_value = 101
        fake_lines = [{"id": "o1", "text": "产品群", "bounds": [10, 20, 60, 18], "center": [40, 29], "words": []}]
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=10, lines=fake_lines))})()

        # 1. 点完画面完全未变 -> 返回 ok=False, errorCode=click_no_effect
        caps_same = [
            dict(ok=True, origWidth=120, origHeight=80, cropOrigin=[0, 0], frameHash="0" * 64, _orig_png=png_dark),
            dict(ok=True, origWidth=120, origHeight=80, cropOrigin=[0, 0], frameHash="0" * 64, _orig_png=png_dark),
        ]
        idx = {"n": 0}
        with patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(caps_same[min(idx.__setitem__("n", idx["n"] + 1) or idx["n"] - 1, 1)])), \
             patch.object(self.engine, "act_input", return_value=dict(ok=True, status="completed_by_host_input", inputOccupied=True)):
            r_dead = self.engine.act_click_text(
                hwnd=101, text="产品群", check_occlusion=True, verify_visual_change=True, verify_settle_ms=50,
            )
            self.assertFalse(r_dead["ok"])
            self.assertEqual(r_dead["errorCode"], "click_no_effect")
            self.assertFalse(r_dead["screenChanged"])

        # 2. 点完画面确实变化 -> 返回 ok=True, screenChanged=True
        caps_diff = [
            dict(ok=True, origWidth=120, origHeight=80, cropOrigin=[0, 0], frameHash="0" * 64, _orig_png=png_dark),
            dict(ok=True, origWidth=120, origHeight=80, cropOrigin=[0, 0], frameHash="f" * 64, _orig_png=png_light),
        ]
        idx["n"] = 0
        with patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(caps_diff[min(idx.__setitem__("n", idx["n"] + 1) or idx["n"] - 1, 1)])), \
             patch.object(self.engine, "act_input", return_value=dict(ok=True, status="completed_by_host_input", inputOccupied=True)):
            r_ok = self.engine.act_click_text(
                hwnd=101, text="产品群", check_occlusion=True, verify_visual_change=True, verify_settle_ms=50,
            )
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertTrue(r_ok["screenChanged"])

    def test_background_wheel_verified_fallback_and_edge_clipping_tag(self):
        """UIA 滚动失败时自动走纯后台 WM_MOUSEWHEEL 并核验像素与 OCR；贴边行自动标 [贴边可能截断]。"""
        import io
        from PIL import Image
        from loop import desktop_ocr as OCR

        def make_png(color):
            buf = io.BytesIO()
            Image.new("RGB", (200, 120), color).save(buf, format="PNG")
            return buf.getvalue()

        png1 = make_png((30, 30, 30))
        png2 = make_png((200, 200, 200))
        self.engine._ocr = type("FakeOcr", (), {
            "recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, lines=[
                {"id": "ocr_0", "text": "被顶边切掉的半句", "bounds": [12, 1, 120, 16], "center": [72, 9], "clipped": True, "clippedEdges": ["top"]},
                {"id": "ocr_1", "text": "正常完整的一行聊天", "bounds": [12, 48, 140, 18], "center": [82, 57]},
            ]))
        })()

        # 1. 画面真变动 -> 0 碰鼠标成功并带回带贴边标注的 OCR 文本
        frames = [
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], _orig_png=png1),
            dict(ok=True, frameHash="f" * 64, cropOrigin=[0, 0], _orig_png=png2),
        ]
        i = {"n": 0}
        with patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(frames[min(i.__setitem__("n", i["n"] + 1) or i["n"] - 1, 1)])):
            res = self.engine._scroll_background_wheel_verified(101, direction="up", settle_ms=50)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["scrollMethod"], "background_wheel")
            self.assertFalse(res["inputOccupied"])
            self.assertTrue(res["screenChanged"])
            self.assertEqual(res["ocrClippedCount"], 1)
            self.assertIn("[贴边可能截断] 被顶边切掉的半句", res["ocrText"])
            self.assertIn("正常完整的一行聊天", res["ocrText"])
            self.user.SendInput.assert_not_called()

        # 2. 画面没变 -> 诚实返回 scroll_no_effect，不报成功
        same = [
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], _orig_png=png1),
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], _orig_png=png1),
        ]
        i["n"] = 0
        with patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(same[min(i.__setitem__("n", i["n"] + 1) or i["n"] - 1, 1)])):
            res2 = self.engine._scroll_background_wheel_verified(101, direction="up", settle_ms=50)
            self.assertFalse(res2["ok"])
            self.assertEqual(res2["errorCode"], "scroll_no_effect")
            self.assertFalse(res2["screenChanged"])
        self.assertEqual(OCR.png_dimensions(png1), (200, 120))

    def test_auto_foreground_announces_countdown_before_taking_focus_and_emits_released(self):
        """需要切前台时必须先出倒计时预告：按 Esc 立刻中止且 0 切窗；放行后才切前台、校验遮挡、执行并提示已归还。"""
        hud_events: list[tuple[str, str, float | None]] = []

        class _FakeHud:
            def show(self, stage: str, label: str, *, progress=None, ttl_sec=14.0):
                hud_events.append((stage, label, progress))

            def clear(self):
                hud_events.append(("cleared", "", None))

        self.engine._hud = _FakeHud()
        # 窗口 101 最初在后台（前台是 200），且未被切到前台前 WindowFromPoint 返回 200（遮挡）
        self.u32_coop.fg_hwnd = 200
        self.user.WindowFromPoint.side_effect = lambda _pt: self.u32_coop.fg_hwnd
        self.user.GetAncestor.side_effect = lambda h, _f: h
        self.user.SendInput.return_value = 1

        # 1. 预告期间按 Esc：绝不切前台、绝不发 SendInput、HUD 明确提示已交还
        ticks = {"n": 0}
        orig_sleep = self.clock.sleep

        def esc_sleep(sec: float) -> None:
            orig_sleep(sec)
            ticks["n"] += 1
            if ticks["n"] == 2:
                self.u32_coop.async_keys[COOP._VK_ESCAPE] = 0x8000

        self.engine._coop._sleep = esc_sleep
        res_cancel = self.engine.act_input(
            hwnd=101,
            steps=[{"action": "click_at", "x": 80, "y": 80}],
            cooperative=True,
            auto_foreground=True,
            check_occlusion=True,
            notice_ms=600,
        )
        self.assertFalse(res_cancel["ok"])
        self.assertEqual(res_cancel["reason"], "physical_key_esc")
        self.assertEqual(self.u32_coop.fg_calls, [])
        self.user.SendInput.assert_not_called()
        self.assertEqual(hud_events[0][0], "notice")
        self.assertIn("微信", hud_events[0][1])
        self.assertIn("需要前台", hud_events[0][1])
        self.assertEqual(hud_events[-1][0], "released")
        self.assertIn("已停止", hud_events[-1][1])

        # 2. 放行预告：倒计时结束后切到前台 -> 遮挡解除 -> 点击成功 -> 展示正在使用与用完归还
        hud_events.clear()
        self.u32_coop.async_keys.clear()
        self.engine._coop._sleep = orig_sleep
        with patch.object(DH.time, "sleep", side_effect=lambda _s: None):
            res_ok = self.engine.act_input(
                hwnd=101,
                steps=[{"action": "click_at", "x": 80, "y": 80}],
                cooperative=True,
                auto_foreground=True,
                check_occlusion=True,
                restore_focus=False,
                notice_ms=300,
            )
        self.assertTrue(res_ok["ok"], res_ok)
        self.assertEqual(self.u32_coop.fg_calls, [101])
        self.assertEqual(self.u32_coop.fg_hwnd, 101)
        stages = [e[0] for e in hud_events]
        self.assertIn("notice", stages)
        self.assertIn("borrowing", stages)
        self.assertEqual(stages[-1], "released")
        self.assertIn("前台操作中", next(lbl for stg, lbl, _ in hud_events if stg == "borrowing"))
        self.assertIn("已完成", hud_events[-1][1])

    def test_direct_live_monitor_capture_works_without_running_helper_process(self):
        """HTTP 服务进程无需启动 helper 子进程也能直接抓取实时窗口画面（修复小窗只能看旧快照的问题）。"""
        from loop import desktop_backend as DB
        backend = DB.HostDesktopBackend()
        self.assertIsNone(backend._helper._proc)
        fake_frame = dict(ok=True, live=True, mime="image/jpeg", dataUrl="data:image/jpeg;base64,abc", windowBounds=dict(x=0, y=0, w=800, h=600))
        with patch.object(COOP, "capture_window_live_frame", return_value=fake_frame) as mock_cap:
            res = backend.capture_monitor_frame("win:65", max_width=640)
            self.assertTrue(res["ok"])
            self.assertTrue(res["live"])
            mock_cap.assert_called_once_with(0x65, max_width=640)

    def test_self_monitor_window_auto_dodges_instead_of_blocking_click(self):
        """挡住点击位置的是「Modot · 桌面监看」自家小窗时，自动把小窗挪去对角角落后再复核放行，绝不自挡点击。"""
        dodged = {"done": False, "pos": None}

        def fake_set_window_pos(hwnd, _after, x, y, _w, _h, _flags):
            if int(hwnd) == 888:
                dodged["done"] = True
                dodged["pos"] = (x, y)
                return 1
            return 1

        self.user.SetWindowPos.side_effect = fake_set_window_pos
        self.user.WindowFromPoint.side_effect = lambda _pt: (101 if dodged["done"] else 888)
        self.user.GetAncestor.side_effect = lambda h, _f: h
        with patch.object(DH, "_window_title", side_effect=lambda h: "Modot · 桌面监看" if int(h) == 888 else "微信"), \
             patch.object(DH, "_window_rect", side_effect=lambda h: [0, 0, 392, 268] if int(h) == 888 else [0, 0, 800, 600]), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None):
            err = self.engine._check_point_occlusion(101, 180, 140)
        self.assertIsNone(err)
        self.assertTrue(dodged["done"])
        self.assertIsNotNone(dodged["pos"])
        # 挪走后的小窗不应再覆盖 (180, 140)
        nx, ny = dodged["pos"]
        self.assertFalse(nx <= 180 <= nx + 392 and ny <= 140 <= ny + 268)

    def test_click_text_returns_closest_candidates_on_ocr_misread(self):
        """OCR 单字误识（如把「云巅」认成「云 A」）时，text_not_found 附带 closestCandidates 供模型秒纠。"""
        fake_lines = [
            {"id": "o1", "text": "文件传输助手", "bounds": [20, 40, 100, 20], "center": [70, 50], "words": []},
            {"id": "o2", "text": "云 A", "bounds": [20, 100, 60, 20], "center": [50, 110], "words": []},
        ]
        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=8, lines=fake_lines))})()
        with patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)):
            res = self.engine.act_click_text(hwnd=101, text="云巅")
        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "text_not_found")
        self.assertTrue(res.get("closestCandidates"))
        self.assertEqual(res["closestCandidates"][0]["text"], "云 A")

    def test_cursor_hud_rect_centers_directly_below_cursor_and_flips_above_taskbar(self):
        """光标跟随胶囊按真实显示器 DPI 缩放并水平居中贴在光标正下方；靠近底边任务栏自动翻到光标正上方。"""
        work = (0, 0, 2560, 1528)  # 2560x1600 @ 150% DPI，扣除 72px 任务栏
        x, y, w, h = DH._compute_cursor_hud_rect((1200, 600), 480, 60, work, scale=1.5)
        self.assertEqual((w, h), (480, 60))
        self.assertEqual(x + w // 2, 1200)
        self.assertEqual(y, 648)  # 600 + round(32 * 1.5)

        # 光标靠近任务栏底部时：必须翻到光标正上方且绝不落进任务栏
        x2, y2, w2, h2 = DH._compute_cursor_hud_rect((1400, 1510), 480, 60, work, scale=1.5)
        self.assertEqual(x2 + w2 // 2, 1400)
        self.assertLess(y2 + h2, 1510)
        self.assertLessEqual(y2 + h2, work[3] - 12)

        # 光标紧贴右边界时：水平安全钳制在工作区内
        x3, y3, w3, h3 = DH._compute_cursor_hud_rect((2540, 500), 480, 54, work, scale=1.5)
        self.assertLessEqual(x3 + w3, work[2] - 12)
        self.assertEqual(y3, 548)

    def test_coop_hud_avoids_corner_overlay_duplication_and_respects_stage_priority(self):
        """键鼠归属状态只走光标正下方 HUD，清除旧窗口角落浮层；后台轻提示绝不覆盖更高优先级的借用/归还态。"""
        cleared = {"n": 0}
        hud_calls: list[tuple[str, str]] = []

        class _FakeOverlay:
            def clear(self):
                cleared["n"] += 1

            def set_focus(self, **_kw):
                raise AssertionError("协作键鼠状态不应再向目标窗口角落叠加重复浮层")

        class _FakeHud:
            def show(self, stage: str, label: str, *, progress=None, ttl_sec=14.0):
                hud_calls.append((stage, label))

            def clear(self):
                hud_calls.append(("cleared", ""))

        self.engine._overlay = _FakeOverlay()
        self.engine._hud = _FakeHud()
        self.engine._emit_coop_status(101, "", "notice", "1.5s 后切到「微信」", progress=0.8)
        self.assertEqual(cleared["n"], 1)
        self.assertEqual(hud_calls[-1][0], "notice")

        # 测试真实 _Win32CoopHud 状态优先级（禁止拉起实际窗口，只验证状态机）
        real_hud = DH._Win32CoopHud()
        with patch.object(DH._Win32CoopHud, "_disabled", staticmethod(lambda: False)), \
             patch.object(real_hud, "_ensure_started", return_value=False):
            real_hud.show_background("Modot 后台查看「微信」 · 未占键鼠", ttl_sec=2.4)
            self.assertEqual(real_hud._state["stage"], "background")
            real_hud.show("released", "Modot 已用完并归还键鼠", ttl_sec=2.6)
            self.assertEqual(real_hud._state["stage"], "released")
            # 高优先级 released 未过期时，后台查看绝不覆盖它
            real_hud.show_background("Modot 后台查看「微信」 · 未占键鼠", ttl_sec=2.4)
            self.assertEqual(real_hud._state["stage"], "released")
            # clear_background 不清 released，但会清 background
            real_hud.clear_background()
            self.assertEqual(real_hud._state["stage"], "released")
            real_hud._state["stage"] = "background"
            real_hud.clear_background()
            self.assertIsNone(real_hud._state)

    def test_click_text_fails_fast_in_background_without_stealing_foreground(self):
        """文字未找到或存在歧义时，click_text 在后台直接返回，绝不弹倒计时、不切前台、不借鼠标。"""
        fake_lines = [{"id": "o1", "text": "其他聊天", "bounds": [20, 40, 100, 20], "center": [70, 50], "words": []}]
        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=8, lines=fake_lines))})()
        self.u32_coop.fg_hwnd = 200
        with patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)):
            res = self.engine.act_click_text(
                hwnd=101,
                text="不存在的目标",
                cooperative=True,
                auto_foreground=True,
                check_occlusion=True,
                notice_ms=600,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "text_not_found")
        self.assertFalse(res["inputOccupied"])
        self.assertEqual(self.u32_coop.fg_calls, [])
        self.user.SendInput.assert_not_called()

    def test_zorder_occlusion_blocks_upper_window_edge_without_touching_mouse(self):
        """即便单点 WindowFromPoint 漏过 Electron/自绘窗上沿，Z 序可见边框核查仍会直接拦下遮挡、0 碰鼠标。"""
        self.user.WindowFromPoint.return_value = 101
        self.user.GetAncestor.return_value = 101
        with patch.object(DH, "_find_occluding_window_in_zorder", return_value=777), \
             patch.object(DH, "_window_title", side_effect=lambda h: "QQ" if int(h) == 777 else "微信"):
            err = self.engine._check_point_occlusion(101, 1559, 337)
        self.assertIsNotNone(err)
        self.assertEqual(err["errorCode"], "target_occluded")
        self.assertEqual(err["occludedBy"], "QQ")
        self.assertFalse(err["inputOccupied"])
        self.user.SendInput.assert_not_called()

    def test_scroll_read_remembers_bg_wheel_support_and_skips_mouse_on_empty_pane(self):
        """同一窗口的同一区域与方向已验证支持纯后台滚轮后，再切到空聊天/触顶区域直接判触顶；跨区域/方向则重新探测不互相污染。"""
        self.engine._bg_wheel_supported_keys = set()
        # 第一次：画面真变动 -> 记住 (hwnd=101, "full", "up") 支持纯后台滚轮
        hashes_1 = ["1" * 64, "2" * 64, "2" * 64]
        i1 = {"n": 0}
        caps_1 = lambda *_a, **_kw: dict(
            ok=True, frameHash=hashes_1[min(i1.__setitem__("n", i1["n"] + 1) or i1["n"] - 1, len(hashes_1) - 1)],
            cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=b"p",
        )
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *_a, **_kw: dict(ok=True, lines=[{"text": "聊天A"}]))})()
        with patch.object(self.engine, "_capture_single_window_png", side_effect=caps_1), \
             patch.object(self.engine, "act_input") as mock_act:
            r1 = self.engine.act_scroll_read(hwnd=101, direction="up", pages=1, settle_ms=80, cooperative=True, try_background_wheel=True, notice_ms=0)
            self.assertTrue(r1["ok"], r1)
            self.assertIn((101, "full", "up"), self.engine._bg_wheel_supported_keys)
            self.assertTrue(r1["screenChanged"])
            self.assertEqual(mock_act.call_count, 0)

        # 第二次：切到空群聊（同一区域/方向且画面完全不变）-> 不再回退 flash_borrow 借鼠标，
        # 仅尝试 background_wheel 并记住 skip 原因，同时遵守「未真翻页时不宣称 reachedBoundary/scrollMethod 成功」诚实不变量
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *_a, **_kw: dict(ok=True, lines=[]))})()
        with patch.object(self.engine, "_capture_single_window_png", return_value=dict(ok=True, frameHash="9" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=b"p")), \
             patch.object(self.engine, "act_input") as mock_act2:
            r2 = self.engine.act_scroll_read(hwnd=101, direction="up", pages=2, settle_ms=80, cooperative=True, try_background_wheel=True, notice_ms=0)
            self.assertTrue(r2["ok"], r2)
            self.assertEqual(r2["scrollMethod"], "none")
            self.assertEqual(r2["attemptedScrollMethods"], ["background_wheel"])
            self.assertEqual(r2["fallbackSkippedReason"], "known_bg_wheel_no_change")
            self.assertEqual(r2["stopReason"], "scroll_no_effect")
            self.assertFalse(r2["inputOccupied"])
            self.assertFalse(r2["reachedBoundary"])
            self.assertFalse(r2["screenChanged"])
            self.assertTrue(r2["scrollNoEffect"])
            self.assertEqual(mock_act2.call_count, 0)

    def test_click_text_atomic_click_and_type_in_single_foreground_borrow(self):
        """click_text 带 type_text/select_all/press_enter 时在同一次前台借用内原子完成点击+等待+输入+回车，用完再还原用户前台。"""
        self.u32_coop.fg_hwnd = 200
        self.user.WindowFromPoint.return_value = 101
        self.user.GetAncestor.return_value = 101
        fake_lines = [{"id": "o1", "text": "搜索", "bounds": [20, 30, 80, 22], "center": [60, 41], "words": []}]
        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=10, lines=fake_lines))})()
        captured_steps: list[list[dict]] = []

        def fake_act_input(**kwargs):
            captured_steps.append(list(kwargs["steps"]))
            # 验证执行输入时目标窗 101 已在前台
            self.assertEqual(self.u32_coop.fg_hwnd, 101)
            return dict(ok=True, status="completed_by_host_input", inputOccupied=True, completedStepIndex=len(kwargs["steps"]), totalSteps=len(kwargs["steps"]))

        with patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)), \
             patch.object(self.engine, "act_input", side_effect=fake_act_input), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None):
            res = self.engine.act_click_text(
                hwnd=101,
                text="搜索",
                type_text="萨雷",
                select_all=True,
                press_enter=True,
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                check_occlusion=True,
                verify_visual_change=False,
                notice_ms=0,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], "clicked_and_typed_live_text")
        self.assertEqual(res["typedText"], "萨雷")
        self.assertTrue(res["pressedEnter"])
        self.assertTrue(res["selectedAll"])
        self.assertTrue(res["focusRestored"])
        self.assertEqual(len(captured_steps), 1)
        self.assertEqual(
            captured_steps[0],
            [
                {"action": "click_at", "x": 60, "y": 41},
                {"action": "wait_ms", "ms": 120},
                {"action": "keypress", "key": "ctrl+a"},
                {"action": "type_text", "text": "萨雷"},
                {"action": "keypress", "key": "enter"},
            ],
        )
        # 先抬到 101 做完全套输入，最后还原用户原前台 200
        self.assertEqual(self.u32_coop.fg_calls, [101, 200])
        self.assertEqual(self.u32_coop.fg_hwnd, 200)

    def test_chromium_scroll_ignores_unread_badge_flicker_and_falls_back_to_flash_borrow(self):
        """QQ/Electron (Chrome_WidgetWin_1) 上微小未读红点像素变动绝不误缓存后台滚轮，应顺利降级到 flash_borrow 并独立分桶缓存。"""
        import io
        from PIL import Image, ImageDraw

        def make_frame(badge_bright: int, shifted: bool = False) -> bytes:
            im = Image.new("RGB", (240, 400), (30, 30, 34))
            dr = ImageDraw.Draw(im)
            if shifted:
                dr.rectangle([10, 40, 220, 360], fill=(210, 210, 215))
            else:
                # 仅在右下角画一颗 14x14 未读数字角标变动（约 0.2% 像素）
                dr.rectangle([200, 120, 214, 134], fill=(badge_bright, 60, 60))
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

        png_before = make_frame(200, shifted=False)
        png_badge_only = make_frame(80, shifted=False)
        png_scrolled = make_frame(200, shifted=True)
        # 帧序列：p0(before) -> bg 探针(仅红点闪变，hash 几乎不变、像素变动 ~0.2%) -> 降级 flash_borrow 后 p1(真正滚动) -> 触底
        caps = [
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=png_before),
            dict(ok=True, frameHash="1" + "0" * 63, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=png_badge_only),
            dict(ok=True, frameHash="f" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=png_scrolled),
            dict(ok=True, frameHash="f" * 64, cropOrigin=[0, 0], windowBounds=dict(x=0, y=0, w=800, h=600), _orig_png=png_scrolled),
        ]
        ci = {"n": 0}
        pages = [[{"text": "群A"}], [{"text": "群B"}]]
        oi = {"n": 0}
        self.engine._bg_wheel_supported_keys = set()
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *_a, **_kw: dict(ok=True, lines=pages[min(oi.__setitem__("n", oi["n"] + 1) or oi["n"] - 1, 1)]))})()
        with patch.object(DH, "_window_class", return_value="Chrome_WidgetWin_1"), \
             patch.object(self.engine, "_capture_single_window_png", side_effect=lambda *_a, **_kw: dict(caps[min(ci.__setitem__("n", ci["n"] + 1) or ci["n"] - 1, len(caps) - 1)])), \
             patch.object(self.engine, "act_input", return_value=dict(ok=True, status="completed_by_host_input", inputOccupied=True, cooperativeMode=True, yieldCount=0, idleWaitMs=0, borrowDurationMs=12)) as mock_act:
            res = self.engine.act_scroll_read(
                hwnd=101,
                direction="down",
                pages=2,
                region_bounds=[0, 60, 240, 400],
                settle_ms=80,
                cooperative=True,
                try_background_wheel=True,
                notice_ms=0,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["scrollMethod"], "flash_borrow")
        self.assertTrue(res["inputOccupied"])
        self.assertTrue(res["screenChanged"])
        self.assertFalse(res.get("scrollNoEffect", False))
        self.assertEqual(self.engine._bg_wheel_supported_keys, set())
        self.assertGreaterEqual(mock_act.call_count, 1)

    def test_walk_uia_skips_hidden_and_zero_size_chromium_ghost_controls(self):
        """Chromium 窗口遍历 UIA 时自动过滤 offscreen 与零尺寸隐藏幽灵控件，避免伪菜单项污染 controls 与正文。"""
        nodes = {
            1: dict(elementId="el_0", role="Document", name="QQ", aid="", enabled=True, offscreen=False, patterns=[], bounds=[0, 0, 800, 600], runtimeId=[1], _fullName="QQ"),
            2: dict(elementId="el_1", role="Button", name="以文件形式发送", aid="", enabled=True, offscreen=False, patterns=["Invoke"], bounds=[0, 0, 0, 0], runtimeId=[2], _fullName="以文件形式发送"),
            3: dict(elementId="el_2", role="MenuItem", name="以图片形式发送", aid="", enabled=True, offscreen=True, patterns=["Invoke"], bounds=[10, 10, 120, 28], runtimeId=[3], _fullName="以图片形式发送"),
            4: dict(elementId="el_3", role="Button", name="搜索", aid="search", enabled=True, offscreen=False, patterns=["Invoke"], bounds=[20, 30, 180, 32], runtimeId=[4], _fullName="搜索"),
        }
        children = {1: [2, 3, 4]}

        def fake_vtbl(ptr, idx, _rt, _at, *args):
            if idx == 4:  # GetFirstChildElement
                kids = children.get(int(args[0]), [])
                if kids:
                    args[1]._obj.value = kids[0]
                    return 0
                return 1
            if idx == 6:  # GetNextSiblingElement
                cur = int(args[0])
                kids = children.get(1, [])
                if cur in kids and kids.index(cur) + 1 < len(kids):
                    args[1]._obj.value = kids[kids.index(cur) + 1]
                    return 0
                return 1
            return 0

        self.engine._walker_ptr = 99
        texts: list[str] = []
        meta = dict(treeBudgetTruncated=False, singleNodeTruncated=False, offscreenTextSkipped=False)
        with patch.object(DH, "_vtbl_call", side_effect=fake_vtbl), \
             patch.object(DH, "_com_release", side_effect=lambda _p: None), \
             patch.object(self.engine, "_element_info", side_effect=lambda p, eid, **_kw: dict(nodes[int(p)], elementId=eid)):
            kept = self.engine._walk_uia(
                1,
                max_nodes=20,
                text_collector=texts,
                text_meta=meta,
                skip_offscreen_controls=True,
            )
        kept_names = [c["name"] for c in kept]
        self.assertIn("搜索", kept_names)
        self.assertNotIn("以文件形式发送", kept_names)
        self.assertNotIn("以图片形式发送", kept_names)
        self.assertNotIn("以文件形式发送", texts)
        self.assertNotIn("以图片形式发送", texts)
        self.assertTrue(meta["offscreenTextSkipped"])

    def test_getdibits_argtypes_compatible_and_ocr_sliding_window_match(self):
        """desktop_coop 与 desktop_helper 同进程加载不冲突 GetDIBits，且长行单字 OCR 偏差能命中而不误点短词。"""
        from loop import desktop_ocr as OCR
        self.assertIs(COOP._gdi32.GetDIBits.argtypes[5], ctypes.c_void_p)
        self.assertIs(DH._gdi32.GetDIBits.argtypes[5], ctypes.c_void_p)
        lines = [
            {"id": "o1", "text": "Libtv登录群(9)", "bounds": [20, 40, 140, 20], "center": [90, 50], "words": []},
            {"id": "o2", "text": "Li b 登录群", "bounds": [20, 80, 120, 20], "center": [80, 90], "words": []},
        ]
        hits = OCR.match_ocr_targets(lines, "Libtw登录群")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["text"], "Libtv登录群(9)")
        # 5 字符缺 2 字（仅 60% 相似）绝不盲点，保留 text_not_found + closestCandidates
        self.assertEqual(OCR.match_ocr_targets([lines[1]], "Libtv"), [])

    def test_synced_system_cursor_renders_all_states_and_restores_cleanly(self):
        """Modot 同步系统指针覆盖全状态精巧尺寸渲染、常驻后台态保持与整轮结束还原。"""
        from loop import desktop_cursor as CUR
        for st in ("background", "notice", "borrowing", "yielding", "released"):
            for kind in ("arrow", "ibeam"):
                bgra, hx, hy = CUR.render_cursor_bgra(st, kind=kind, progress=(0.6 if st == "notice" else None), size=44)
                self.assertEqual(len(bgra), 44 * 44 * 4)
                self.assertGreaterEqual(hx, 0)
                self.assertGreaterEqual(hy, 0)

        cur = CUR.ModotSystemCursor()
        applied_slots: list[int] = []
        restored = {"n": 0}
        with patch.object(CUR, "is_cursor_sync_disabled", return_value=False), \
             patch.object(CUR, "_create_hcursor_from_bgra", return_value=12345), \
             patch.object(CUR._user32, "SetSystemCursor", side_effect=lambda h, s: (applied_slots.append(int(s)), 1)[1]), \
             patch.object(CUR, "restore_system_cursors", side_effect=lambda **kw: (restored.__setitem__("n", restored["n"] + 1), True)[1]):
            self.assertTrue(cur.set_background(ttl_sec=45.0))
            self.assertEqual(applied_slots, [CUR.OCR_NORMAL, CUR.OCR_HAND, CUR.OCR_APPSTARTING, CUR.OCR_IBEAM])
            self.assertEqual(cur._stage, "background")
            self.assertTrue(cur._session_active)

            # 进入 borrowing 后，后台查看不可覆盖它
            applied_slots.clear()
            self.assertTrue(cur.set_stage("borrowing", ttl_sec=5.0))
            self.assertEqual(cur._stage, "borrowing")
            self.assertEqual(len(applied_slots), 4)
            self.assertFalse(cur.set_background(ttl_sec=45.0))
            self.assertEqual(cur._stage, "borrowing")

            # 会话内 released 到期时应平滑回落到常驻 background，直到整轮结束 end_session 才彻底还原
            self.assertTrue(cur.set_stage("released", ttl_sec=0.4))
            cur.end_session()
            self.assertFalse(cur._session_active)
            # released 未过期前仍短暂保留对勾确认，不立即清掉
            self.assertEqual(restored["n"], 0)
            cur.restore()
            self.assertEqual(restored["n"], 1)
            self.assertFalse(cur._active)
        cur.close()

    def test_click_text_auto_restores_users_original_foreground_window(self):
        """Modot 自动切到目标窗完成点击后，自动把用户原本正在用的前台窗口归还回去，且绝不抢第三窗口。"""
        hud_events: list[tuple[str, str]] = []

        class _FakeHud:
            def show(self, stage: str, label: str, *, progress=None, ttl_sec=14.0):
                hud_events.append((stage, label))

            def clear(self):
                hud_events.append(("cleared", ""))

        self.engine._hud = _FakeHud()
        self.u32_coop.fg_hwnd = 200  # 用户原本正在使用窗口 200
        self.user.WindowFromPoint.side_effect = lambda _pt: self.u32_coop.fg_hwnd
        self.user.GetAncestor.side_effect = lambda h, _f: h
        self.user.SendInput.return_value = 1
        fake_lines = [{"id": "o1", "text": "登录群", "bounds": [20, 100, 80, 22], "center": [60, 111], "words": []}]
        fake_cap = dict(ok=True, origWidth=800, origHeight=600, cropOrigin=[0, 0], frameHash="1" * 64, _orig_png=b"png")
        self.engine._ocr = type("FakeOcr", (), {"recognize_png": staticmethod(lambda *a, **kw: dict(ok=True, elapsedMs=10, lines=fake_lines))})()
        with patch.object(self.engine, "_capture_single_window_png", return_value=dict(fake_cap)), \
             patch.object(DH.time, "sleep", side_effect=lambda _s: None):
            res = self.engine.act_click_text(
                hwnd=101,
                text="登录群",
                cooperative=True,
                auto_foreground=True,
                restore_focus=True,
                check_occlusion=True,
                verify_visual_change=False,
                notice_ms=0,
            )
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("broughtToForeground"))
        self.assertTrue(res.get("focusRestored"))
        # 先切到 101 完成点击，用完后自动把原来的前台 200 归还给用户
        self.assertEqual(self.u32_coop.fg_calls, [101, 200])
        self.assertEqual(self.u32_coop.fg_hwnd, 200)
        self.assertEqual(hud_events[-1], ("released", "已完成 · 已还原前台"))

    def test_host_backend_defaults_restore_focus_true_in_cooperative_mode(self):
        """HostDesktopBackend 在协作模式下默认开启 restore_focus=True，用完自动归还原前台。"""
        from loop import desktop_backend as DB
        backend = DB.HostDesktopBackend()
        captured: dict = {}
        with patch.object(backend, "_dispatch", side_effect=lambda m, p, **_kw: (captured.update(p), dict(ok=True))[1]):
            backend.act("win:65", action="click_text", text="登录群")
        self.assertTrue(captured.get("cooperative"))
        self.assertTrue(captured.get("auto_foreground"))
        self.assertTrue(captured.get("restore_focus"))

    def test_synced_system_cursor_stays_disabled_under_headless_harness_flag(self):
        """自动化测试环境 HARNESS_START_HIDDEN=1 下绝不修改宿主机真实系统指针。"""
        from loop import desktop_cursor as CUR
        with patch.dict(DH.os.environ, {"HARNESS_START_HIDDEN": "1"}):
            self.assertTrue(CUR.is_cursor_sync_disabled())
            cur = CUR.ModotSystemCursor()
            self.assertFalse(cur.set_stage("borrowing", ttl_sec=2.0))
            self.assertFalse(cur._active)


if __name__ == "__main__":
    unittest.main()
