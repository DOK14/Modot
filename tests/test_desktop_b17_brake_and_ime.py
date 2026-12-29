#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Batch 17 unit & stress tests for M2-4 (Brake Reliability) and M2-5 (IME Awareness).

All Win32 hook, GetLastInputInfo, GetAsyncKeyState, cursor, message-pump, and imm32
calls are mocked in-memory so tests run deterministically and NEVER mutate live user
input or system IME state.
"""
from __future__ import annotations

from collections import deque
import ctypes
import ctypes.wintypes as wt
import hashlib
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zlib

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_coop as COOP
from loop import desktop_helper as DH
from loop.desktop_cu import input_actions as IA
from loop.desktop_cu import win32_core as WC


class _FakeHookPumpEnv:
    """In-memory Win32 hook + message-pump + GetLastInputInfo + cursor + SendInput harness.

    Supports realistic simulation of:
    - Dedicated hook thread message queue (GetMessageW / PostThreadMessageW / PeekMessageW)
    - Hook installation failure (mouse or keyboard SetWindowsHookExW -> 0)
    - Hook pump freeze / heartbeat timeout (stalled GetMessageW)
    - Hook pump error (GetMessageW -> -1)
    - Silent OS unhook (LowLevelHooksTimeout: pump stays alive & acks heartbeats,
      while external user events and/or synthetic echoes stop reaching hook callbacks)
    - Fallback polling via GetLastInputInfo, GetCursorPos, and GetAsyncKeyState
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._msg_cv = threading.Condition(self._lock)
        self._queues: dict[int, deque[tuple[int, int, int]]] = {}
        self._next_tid = 41000
        self._tid_map: dict[int, int] = {}

        self.hooks: dict[int, object] = {}
        self.hook_handles: dict[int, int] = {}
        self.unhooked: list[int] = []
        self.hook_thread_ids: list[int] = []

        # Failure-mode knobs
        self.fail_mouse_hook = False
        self.fail_kb_hook = False
        self.pump_error = False
        self.stall_pump = False
        self.fail_post_thread_msg = False
        self.silently_unhooked = False
        self.drop_synthetic_echo = False

        # Simulated host state
        self.fg_hwnd = 7001
        self.cursor = [500, 400]
        self.async_keys: dict[int, int] = {}
        self.tick_origin = time.monotonic()
        self.base_tick_ms = 500_000
        self.last_input_tick_ms = self.base_tick_ms - 5_000

        # Sent input capture
        self.sent_events: list[tuple[str, int, int, int]] = []
        self.send_input_raises: Exception | None = None
        self.send_input_fail_on: int | None = None
        self.switch_fg_after_first_key = False
        self.other_hwnd = 9002

        self.kernel32 = self._build_kernel32()
        self.user32 = self._build_user32()

    def now_tick_ms(self) -> int:
        return (self.base_tick_ms + int((time.monotonic() - self.tick_origin) * 1000)) & 0xFFFFFFFF

    def _current_fake_tid(self) -> int:
        py_tid = threading.get_ident()
        with self._lock:
            tid = self._tid_map.get(py_tid)
            if tid is None:
                tid = self._next_tid
                self._next_tid += 1
                self._tid_map[py_tid] = tid
                self._queues.setdefault(tid, deque())
            return tid

    def post_message(self, tid: int, msg: int, wp: int = 0, lp: int = 0) -> bool:
        with self._msg_cv:
            if self.fail_post_thread_msg and msg != COOP.WM_QUIT:
                return False
            q = self._queues.setdefault(int(tid), deque())
            q.append((int(msg), int(wp), int(lp)))
            self._msg_cv.notify_all()
            return True

    def inject_user_mouse_move(self, new_x: int, new_y: int) -> None:
        """Simulate real user moving mouse; updates OS cursor & tick and invokes mouse hook unless silently unhooked."""
        with self._lock:
            self.cursor = [int(new_x), int(new_y)]
            self.last_input_tick_ms = self.now_tick_ms()
            cb = None if self.silently_unhooked else self.hooks.get(COOP.WH_MOUSE_LL)
        if cb is not None:
            data = COOP.MSLLHOOKSTRUCT()
            data.pt.x = int(new_x)
            data.pt.y = int(new_y)
            data.flags = 0
            data.time = self.last_input_tick_ms
            data.dwExtraInfo = 0
            cb(0, COOP.WM_MOUSEMOVE, ctypes.addressof(data))

    def inject_user_mouse_click(self, vk: int = 0x01) -> None:
        with self._lock:
            self.async_keys[int(vk)] = 0x8000
            self.last_input_tick_ms = self.now_tick_ms()
            cb = None if self.silently_unhooked else self.hooks.get(COOP.WH_MOUSE_LL)
        if cb is not None:
            wm = {0x01: COOP.WM_LBUTTONDOWN, 0x02: COOP.WM_RBUTTONDOWN, 0x04: COOP.WM_MBUTTONDOWN}.get(
                int(vk), COOP.WM_LBUTTONDOWN
            )
            data = COOP.MSLLHOOKSTRUCT()
            data.pt.x, data.pt.y = self.cursor
            data.time = self.last_input_tick_ms
            data.dwExtraInfo = 0
            cb(0, wm, ctypes.addressof(data))

    def inject_user_key(self, vk: int = COOP._VK_ESCAPE) -> None:
        """Simulate real user pressing a key (default Esc); invokes kb hook unless silently unhooked."""
        with self._lock:
            self.async_keys[int(vk)] = 0x8000
            self.last_input_tick_ms = self.now_tick_ms()
            cb = None if self.silently_unhooked else self.hooks.get(COOP.WH_KEYBOARD_LL)
        if cb is not None:
            data = COOP.KBDLLHOOKSTRUCT()
            data.vkCode = int(vk)
            data.time = self.last_input_tick_ms
            data.dwExtraInfo = 0
            cb(0, COOP.WM_KEYDOWN, ctypes.addressof(data))

    def inject_last_input_tick_only(self) -> None:
        """Simulate user keyboard activity observed solely via GetLastInputInfo tick progression."""
        with self._lock:
            self.last_input_tick_ms = (self.now_tick_ms() + 17) & 0xFFFFFFFF

    def _build_kernel32(self):
        env = self

        class _FakeKernel32:
            def GetTickCount(self) -> int:
                return env.now_tick_ms()

            def GetCurrentThreadId(self) -> int:
                return env._current_fake_tid()

            def GetCurrentThread(self) -> int:
                return 0x7777

            def SetThreadPriority(self, _h, _prio) -> int:
                return 1

        return _FakeKernel32()

    def _build_user32(self):
        env = self

        class _FakeUser32:
            def IsWindow(self, _hwnd) -> int:
                return 1

            def IsIconic(self, _hwnd) -> int:
                return 0

            def GetForegroundWindow(self) -> int:
                return env.fg_hwnd

            def GetSystemMetrics(self, idx: int) -> int:
                return {76: 0, 77: 0, 78: 1920, 79: 1080}.get(int(idx), 1080)

            def GetCursorPos(self, ptr) -> int:
                pt = ctypes.cast(ptr, ctypes.POINTER(wt.POINT)).contents
                with env._lock:
                    pt.x, pt.y = env.cursor[0], env.cursor[1]
                return 1

            def SetCursorPos(self, x: int, y: int) -> int:
                with env._lock:
                    env.cursor = [int(x), int(y)]
                return 1

            def GetAsyncKeyState(self, vk: int) -> int:
                with env._lock:
                    return int(env.async_keys.get(int(vk), 0))

            def GetLastInputInfo(self, ptr) -> int:
                lii = ctypes.cast(ptr, ctypes.POINTER(COOP.LASTINPUTINFO)).contents
                with env._lock:
                    lii.dwTime = env.last_input_tick_ms & 0xFFFFFFFF
                return 1

            def GetWindowThreadProcessId(self, _hwnd, pid_ptr) -> int:
                if pid_ptr is not None:
                    pid_ptr._obj.value = 1234
                return 5555

            def SetWindowsHookExW(self, hook_id: int, cb, _mod, _tid) -> int:
                tid = env._current_fake_tid()
                with env._lock:
                    env.hook_thread_ids.append(tid)
                    if hook_id == COOP.WH_MOUSE_LL and env.fail_mouse_hook:
                        return 0
                    if hook_id == COOP.WH_KEYBOARD_LL and env.fail_kb_hook:
                        return 0
                    handle = 0x1000 + int(hook_id)
                    env.hooks[int(hook_id)] = cb
                    env.hook_handles[int(hook_id)] = handle
                    return handle

            def UnhookWindowsHookEx(self, handle: int) -> int:
                with env._lock:
                    env.unhooked.append(int(handle))
                    for k, h in list(env.hook_handles.items()):
                        if h == int(handle):
                            env.hooks.pop(k, None)
                            env.hook_handles.pop(k, None)
                return 1

            def CallNextHookEx(self, _hhk, _code, _wp, _lp) -> int:
                return 0

            def PeekMessageW(self, _msg_ptr, _hwnd, _fmin, _fmax, _rem) -> int:
                env._current_fake_tid()
                return 0

            def GetMessageW(self, msg_ptr, _hwnd, _fmin, _fmax) -> int:
                tid = env._current_fake_tid()
                if env.pump_error:
                    return -1
                with env._msg_cv:
                    while True:
                        q = env._queues.setdefault(tid, deque())
                        if q:
                            m_id, wp, lp = q.popleft()
                            if m_id == COOP.WM_QUIT:
                                return 0
                            if env.stall_pump:
                                # Simulate hung/starved message pump ignoring non-QUIT heartbeats
                                continue
                            msg = ctypes.cast(msg_ptr, ctypes.POINTER(wt.MSG)).contents
                            msg.message = m_id
                            msg.wParam = wp
                            msg.lParam = lp
                            return 1
                        env._msg_cv.wait(timeout=0.05)

            def TranslateMessage(self, _msg_ptr) -> int:
                return 1

            def DispatchMessageW(self, _msg_ptr) -> int:
                return 0

            def PostThreadMessageW(self, tid: int, msg: int, wp: int, lp: int) -> int:
                return 1 if env.post_message(int(tid), int(msg), int(wp), int(lp)) else 0

            def SendInput(self, count: int, ptr, _size: int) -> int:
                if env.send_input_raises is not None:
                    raise env.send_input_raises
                arr = ctypes.cast(ptr, ctypes.POINTER(DH.INPUT))
                for i in range(int(count)):
                    if env.send_input_fail_on is not None and len(env.sent_events) == env.send_input_fail_on:
                        return 0
                    pkt = arr[i]
                    if pkt.type == DH.INPUT_MOUSE:
                        mi = pkt.u.mi
                        px = int(round(mi.dx * 1919.0 / 65535.0))
                        py = int(round(mi.dy * 1079.0 / 65535.0))
                        with env._lock:
                            env.cursor = [px, py]
                            env.last_input_tick_ms = env.now_tick_ms()
                            env.sent_events.append(("mouse", int(mi.dwFlags), px, py))
                            cb = None if (env.silently_unhooked or env.drop_synthetic_echo) else env.hooks.get(COOP.WH_MOUSE_LL)
                        if cb is not None:
                            st = COOP.MSLLHOOKSTRUCT()
                            st.pt.x, st.pt.y = px, py
                            st.dwExtraInfo = int(mi.dwExtraInfo)
                            cb(0, COOP.WM_MOUSEMOVE, ctypes.addressof(st))
                    elif pkt.type == DH.INPUT_KEYBOARD:
                        ki = pkt.u.ki
                        up = bool(ki.dwFlags & DH.KEYEVENTF_KEYUP)
                        with env._lock:
                            env.last_input_tick_ms = env.now_tick_ms()
                            env.sent_events.append(("key", int(ki.wVk), int(ki.wScan), 1 if up else 0))
                            if ki.wVk == COOP._VK_ESCAPE:
                                env.async_keys[COOP._VK_ESCAPE] = 0 if up else 0x8000
                            if env.switch_fg_after_first_key and not up:
                                env.fg_hwnd = env.other_hwnd
                            cb = None if (env.silently_unhooked or env.drop_synthetic_echo) else env.hooks.get(COOP.WH_KEYBOARD_LL)
                        if cb is not None:
                            st = COOP.KBDLLHOOKSTRUCT()
                            st.vkCode = int(ki.wVk)
                            st.dwExtraInfo = int(ki.dwExtraInfo)
                            cb(0, 0x0101 if up else COOP.WM_KEYDOWN, ctypes.addressof(st))
                return int(count)

        return _FakeUser32()


class _FakeImeEnv:
    """In-memory Win32 IME + keyboard layout + SendInput mock tracking exact call timeline."""

    def __init__(
        self,
        *,
        hkl: int = 0x08040804,
        ime_hwnd: int = 0x9901,
        open_status: int = 1,
        conversion_mode: int = 0x0401,  # IME_CMODE_NATIVE | sentence bit
        hung_window: bool = False,
        fail_get_conv: bool = False,
    ) -> None:
        self.fg_hwnd = 7001
        self.hkl = int(hkl)
        self.ime_hwnd = int(ime_hwnd)
        self.open_status = int(open_status)
        self.conversion_mode = int(conversion_mode)
        self.hung_window = bool(hung_window)
        self.fail_get_conv = bool(fail_get_conv)

        # Unified ordered event log so tests verify exact BEFORE / DURING / AFTER sequencing!
        self.timeline: list[tuple] = []
        self.ime_set_calls: list[tuple[int, int]] = []
        self.ime_get_calls: list[int] = []
        self.ime_timeouts: list[tuple[int, int]] = []  # (flags, timeout_ms)
        self.sent_keys: list[tuple[int, int, bool, int, int]] = []  # (vk, scan, up, open_at_send, conv_at_send)
        self.raise_on_send_input: Exception | None = None
        self.fail_send_on_index: int | None = None
        self.lose_focus_after_first_key = False
        self.other_hwnd = 8888

        self.imm32 = self._build_imm32()
        self.user32 = self._build_user32()

    def _build_imm32(self):
        env = self

        class _FakeImm32:
            def ImmGetDefaultIMEWnd(self, hwnd: int) -> int:
                env.timeline.append(("ImmGetDefaultIMEWnd", int(hwnd)))
                return env.ime_hwnd

        return _FakeImm32()

    def _build_user32(self):
        env = self

        class _FakeUser32:
            def IsWindow(self, _hwnd) -> int:
                return 1

            def IsIconic(self, _hwnd) -> int:
                return 0

            def GetForegroundWindow(self) -> int:
                return env.fg_hwnd

            def GetCursorPos(self, _ptr) -> int:
                return 1

            def GetAsyncKeyState(self, _vk: int) -> int:
                return 0

            def GetWindowThreadProcessId(self, _hwnd, pid_ptr) -> int:
                if pid_ptr is not None:
                    pid_ptr._obj.value = 3333
                return 6666

            def GetKeyboardLayout(self, tid: int) -> int:
                env.timeline.append(("GetKeyboardLayout", int(tid)))
                return env.hkl

            def GetGUIThreadInfo(self, _tid, _gti_ptr) -> int:
                return 0

            def GetClassNameW(self, _hwnd, buf, buf_len) -> int:
                s = "Notepad"[: max(0, int(buf_len) - 1)]
                buf.value = s
                return len(s)

            def SendMessageTimeoutW(self, hwnd, msg, wparam, lparam, flags, timeout_ms, res_ptr) -> int:
                if int(msg) != IA.WM_IME_CONTROL:
                    return 0
                env.ime_timeouts.append((int(flags), int(timeout_ms)))
                if env.hung_window:
                    env.timeline.append(("WM_IME_CONTROL_TIMEOUT", int(wparam), int(lparam)))
                    return 0
                cmd = int(wparam)
                val = int(lparam)
                if cmd == IA.IMC_GETOPENSTATUS:
                    env.ime_get_calls.append(cmd)
                    env.timeline.append(("IMC_GETOPENSTATUS", env.open_status))
                    res_ptr._obj.value = env.open_status
                    return 1
                if cmd == IA.IMC_GETCONVERSIONMODE:
                    env.ime_get_calls.append(cmd)
                    if env.fail_get_conv:
                        env.timeline.append(("IMC_GETCONVERSIONMODE_FAIL", 0))
                        return 0
                    env.timeline.append(("IMC_GETCONVERSIONMODE", env.conversion_mode))
                    res_ptr._obj.value = env.conversion_mode
                    return 1
                if cmd == IA.IMC_SETOPENSTATUS:
                    env.open_status = val
                    env.ime_set_calls.append((cmd, val))
                    env.timeline.append(("IMC_SETOPENSTATUS", val))
                    res_ptr._obj.value = 1
                    return 1
                if cmd == IA.IMC_SETCONVERSIONMODE:
                    env.conversion_mode = val
                    env.ime_set_calls.append((cmd, val))
                    env.timeline.append(("IMC_SETCONVERSIONMODE", val))
                    res_ptr._obj.value = 1
                    return 1
                return 0

            def SendInput(self, count: int, ptr, _size: int) -> int:
                if env.raise_on_send_input is not None:
                    raise env.raise_on_send_input
                arr = ctypes.cast(ptr, ctypes.POINTER(DH.INPUT))
                for i in range(int(count)):
                    if env.fail_send_on_index is not None and len(env.sent_keys) == env.fail_send_on_index:
                        return 0
                    pkt = arr[i]
                    if pkt.type == DH.INPUT_KEYBOARD:
                        ki = pkt.u.ki
                        up = bool(ki.dwFlags & DH.KEYEVENTF_KEYUP)
                        env.sent_keys.append((int(ki.wVk), int(ki.wScan), up, env.open_status, env.conversion_mode))
                        env.timeline.append(("SendKey", int(ki.wVk), int(ki.wScan), up, env.open_status, env.conversion_mode))
                        if env.lose_focus_after_first_key and not up:
                            env.fg_hwnd = env.other_hwnd
                return int(count)

        return _FakeUser32()


def _start_cpu_ocr_load(stop_ev: threading.Event, workers: int = 4) -> list[threading.Thread]:
    """Spawn concurrent CPU + simulated PNG/OCR compression threads to stress GIL contention."""
    payload = (b"ModotOCRFramePixelBuffer_0123456789ABCDEF" * 600)

    def _burn() -> None:
        h = payload
        while not stop_ev.is_set():
            comp = zlib.compress(h, level=1)
            hashlib.sha256(comp).digest()

    threads = [threading.Thread(target=_burn, daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    return threads


@unittest.skipUnless(sys.platform == "win32", "Windows M2-4 brake reliability tests")
class Batch17BrakeReliabilityTests(unittest.TestCase):
    """M2-4: Dedicated hook thread, periodic liveness watchdog, fallback polling & <200ms stress tests."""

    def _make_engine(self) -> DH.DesktopHelperEngine:
        eng = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        eng._self_elevated = False
        eng._snapshots = {}
        eng._overlay = None
        eng._hud = None
        eng._cursor = None
        eng._coop = None
        return eng

    def test_01_dedicated_hook_thread_heartbeat_and_self_echo_stay_healthy(self):
        """Low-level hooks run on a dedicated isolated thread, ack heartbeats, ignore own SendInput, and stay healthy."""
        env = _FakeHookPumpEnv()
        eng = self._make_engine()
        caller_tid = env.kernel32.GetCurrentThreadId()

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 1280, 800]):
            res = eng.act_input(
                hwnd=7001,
                steps=[
                    {"action": "move", "x": 120, "y": 140},
                    {"action": "wait_ms", "ms": 140},
                    {"action": "click_at", "x": 150, "y": 160},
                ],
                relative_to_window=True,
                check_active_user_input=False,
                enable_physical_brake=True,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["brakeMode"], COOP.BRAKE_MODE_HOOK)
        self.assertTrue(res["hookHealthy"])
        self.assertNotIn("brakeDegradedWarning", res)
        # Hooks were installed on a dedicated thread distinct from the caller thread
        self.assertEqual(len(env.hook_thread_ids), 2)
        self.assertTrue(all(tid != caller_tid for tid in env.hook_thread_ids))
        # Both hooks were cleanly unhooked in finally
        self.assertIn(0x1000 + COOP.WH_MOUSE_LL, env.unhooked)
        self.assertIn(0x1000 + COOP.WH_KEYBOARD_LL, env.unhooked)

    def test_02_stress_normal_hook_mode_aborts_under_200ms_with_concurrent_cpu_ocr_load(self):
        """Under heavy concurrent CPU/OCR load, user mouse move and Esc press both abort in < 200ms in hook mode."""
        for trigger_kind, expected_reason in (("move", "physical_mouse_move"), ("esc", "physical_key_esc")):
            with self.subTest(trigger=trigger_kind):
                env = _FakeHookPumpEnv()
                eng = self._make_engine()
                load_stop = threading.Event()
                workers = _start_cpu_ocr_load(load_stop, workers=4)
                injected_at: list[float] = []
                res_box: list[dict] = []

                def _run_input():
                    with patch.object(DH, "_user32", env.user32), \
                         patch.object(DH, "_kernel32", env.kernel32), \
                         patch.object(DH, "_is_process_elevated", return_value=False), \
                         patch.object(DH, "_window_rect", return_value=[0, 0, 1280, 800]):
                        res_box.append(eng.act_input(
                            hwnd=7001,
                            steps=[
                                {"action": "move", "x": 100, "y": 100},
                                {"action": "wait_ms", "ms": 2000},
                                {"action": "click_at", "x": 200, "y": 200},
                            ],
                            check_active_user_input=False,
                            enable_physical_brake=True,
                        ))

                try:
                    t = threading.Thread(target=_run_input, daemon=True)
                    t.start()
                    # Wait until hooks are installed and act_input has started executing
                    deadline = time.monotonic() + 2.0
                    while time.monotonic() < deadline and (
                        COOP.WH_MOUSE_LL not in env.hooks or len(env.sent_events) == 0
                    ):
                        time.sleep(0.005)
                    self.assertIn(COOP.WH_MOUSE_LL, env.hooks)
                    time.sleep(0.03)

                    t0 = time.monotonic()
                    injected_at.append(t0)
                    if trigger_kind == "move":
                        env.inject_user_mouse_move(640, 520)
                    else:
                        env.inject_user_key(COOP._VK_ESCAPE)

                    t.join(timeout=1.0)
                    abort_ms = (time.monotonic() - t0) * 1000.0
                finally:
                    load_stop.set()
                    for w in workers:
                        w.join(timeout=1.0)

                self.assertEqual(len(res_box), 1)
                res = res_box[0]
                self.assertFalse(res["ok"], res)
                self.assertTrue(res["reclaimedByUser"])
                self.assertEqual(res["reason"], expected_reason)
                self.assertEqual(res["brakeMode"], COOP.BRAKE_MODE_HOOK)
                self.assertTrue(res["hookHealthy"])
                self.assertLess(abort_ms, 200.0, f"Hook mode {trigger_kind} abort took {abort_ms:.1f}ms (>= 200ms)")

    def test_03_hook_install_failure_degrades_to_fallback_polling_surfaces_warning_and_aborts_under_200ms(self):
        """If SetWindowsHookExW fails, monitor immediately degrades to fallback_polling, surfaces warning, and aborts < 200ms."""
        for fail_mouse, fail_kb, trigger_kind, expected_reason in (
            (True, False, "move", "physical_mouse_move"),
            (False, True, "esc", "physical_key_esc"),
            (True, True, "tick", "physical_key_press"),
            (True, True, "click", "physical_mouse_click"),
        ):
            with self.subTest(fail_mouse=fail_mouse, fail_kb=fail_kb, trigger=trigger_kind):
                env = _FakeHookPumpEnv()
                env.fail_mouse_hook = fail_mouse
                env.fail_kb_hook = fail_kb
                eng = self._make_engine()
                eng._coop = COOP.CooperativeInputController(user32=env.user32, kernel32=env.kernel32)
                load_stop = threading.Event()
                workers = _start_cpu_ocr_load(load_stop, workers=3)
                res_box: list[dict] = []

                with tempfile.TemporaryDirectory() as td:
                    status_file = Path(td) / "coop-state.json"

                    def _run_input():
                        with patch.object(DH, "_user32", env.user32), \
                             patch.object(DH, "_kernel32", env.kernel32), \
                             patch.object(DH, "_is_process_elevated", return_value=False), \
                             patch.object(DH, "_window_title", return_value="Editor"), \
                             patch.object(DH, "_window_rect", return_value=[0, 0, 1280, 800]):
                            res_box.append(eng.act_input(
                                hwnd=7001,
                                steps=[
                                    {"action": "wait_ms", "ms": 2000},
                                    {"action": "click_at", "x": 150, "y": 150},
                                ],
                                cooperative=True,
                                check_active_user_input=False,
                                enable_physical_brake=True,
                                notice_ms=0,
                                max_yields=0,
                                status_path=str(status_file),
                            ))

                    try:
                        t = threading.Thread(target=_run_input, daemon=True)
                        t.start()
                        # Wait until fallback mode is active
                        deadline = time.monotonic() + 1.0
                        while time.monotonic() < deadline and eng._coop.brake_status().get("hookHealthy", True):
                            time.sleep(0.005)
                        self.assertFalse(eng._coop.brake_status()["hookHealthy"])
                        self.assertEqual(eng._coop.brake_status()["brakeMode"], COOP.BRAKE_MODE_FALLBACK_POLLING)

                        t0 = time.monotonic()
                        if trigger_kind == "move":
                            env.inject_user_mouse_move(720, 610)
                        elif trigger_kind == "esc":
                            env.inject_user_key(COOP._VK_ESCAPE)
                        elif trigger_kind == "click":
                            env.inject_user_mouse_click(0x01)
                        else:
                            env.inject_last_input_tick_only()

                        t.join(timeout=1.0)
                        abort_ms = (time.monotonic() - t0) * 1000.0
                    finally:
                        load_stop.set()
                        for w in workers:
                            w.join(timeout=1.0)

                    self.assertEqual(len(res_box), 1)
                    res = res_box[0]
                    self.assertFalse(res["ok"], res)
                    self.assertTrue(res["reclaimedByUser"])
                    self.assertEqual(res["reason"], expected_reason)
                    self.assertEqual(res["brakeMode"], COOP.BRAKE_MODE_FALLBACK_POLLING)
                    self.assertFalse(res["hookHealthy"])
                    self.assertEqual(res["brakeDegradedReason"], "hook_install_failed")
                    self.assertTrue(res.get("brakeDegradedWarning"))
                    self.assertLess(abort_ms, 200.0, f"Fallback {trigger_kind} abort took {abort_ms:.1f}ms (>= 200ms)")

                    # Verify partial hook was cleaned up if one succeeded and the other failed
                    if fail_mouse != fail_kb:
                        self.assertEqual(len(env.hooks), 0)
                        self.assertGreaterEqual(len(env.unhooked), 1)

                    # Verify coop status file also surfaced the degraded brake metadata
                    coop_st = COOP.read_coop_status(status_file)
                    self.assertIsNotNone(coop_st)
                    self.assertEqual(coop_st["brakeMode"], COOP.BRAKE_MODE_FALLBACK_POLLING)
                    self.assertFalse(coop_st["hookHealthy"])
                    self.assertTrue(coop_st.get("brakeDegradedWarning"))

    def test_04_silent_unhook_detected_by_watchdog_degrades_and_aborts_under_200ms(self):
        """Silent OS unhook (pump alive, hooks silently dropped): watchdog detects, degrades, warns, and aborts < 200ms."""
        for trigger_kind, expected_reason in (
            ("move", "physical_mouse_move"),
            ("esc", "physical_key_esc"),
            ("tick", "physical_key_press"),
        ):
            with self.subTest(trigger=trigger_kind):
                env = _FakeHookPumpEnv()
                eng = self._make_engine()
                eng._coop = COOP.CooperativeInputController(user32=env.user32, kernel32=env.kernel32)
                res_box: list[dict] = []

                def _run_input():
                    with patch.object(DH, "_user32", env.user32), \
                         patch.object(DH, "_kernel32", env.kernel32), \
                         patch.object(DH, "_is_process_elevated", return_value=False), \
                         patch.object(DH, "_window_title", return_value="Editor"), \
                         patch.object(DH, "_window_rect", return_value=[0, 0, 1280, 800]):
                        res_box.append(eng.act_input(
                            hwnd=7001,
                            steps=[{"action": "wait_ms", "ms": 2000}],
                            cooperative=True,
                            check_active_user_input=False,
                            enable_physical_brake=True,
                            notice_ms=0,
                            max_yields=0,
                        ))

                t = threading.Thread(target=_run_input, daemon=True)
                t.start()
                deadline = time.monotonic() + 1.5
                while time.monotonic() < deadline and COOP.WH_MOUSE_LL not in env.hooks:
                    time.sleep(0.005)
                self.assertIn(COOP.WH_MOUSE_LL, env.hooks)
                time.sleep(0.04)

                # Simulate Windows silently removing hooks under LowLevelHooksTimeout while pump stays alive
                env.silently_unhooked = True
                t0 = time.monotonic()
                if trigger_kind == "move":
                    env.inject_user_mouse_move(820, 610)
                elif trigger_kind == "esc":
                    env.inject_user_key(COOP._VK_ESCAPE)
                else:
                    env.inject_last_input_tick_only()

                t.join(timeout=1.5)
                abort_ms = (time.monotonic() - t0) * 1000.0

                self.assertEqual(len(res_box), 1)
                res = res_box[0]
                self.assertFalse(res["ok"], res)
                self.assertTrue(res["reclaimedByUser"])
                self.assertEqual(res["reason"], expected_reason)
                self.assertEqual(res["brakeMode"], COOP.BRAKE_MODE_FALLBACK_POLLING)
                self.assertFalse(res["hookHealthy"])
                self.assertEqual(res["brakeDegradedReason"], "hook_silent_unhook")
                self.assertTrue(res.get("brakeDegradedWarning"))
                self.assertLess(abort_ms, 200.0, f"Silent-unhook {trigger_kind} abort took {abort_ms:.1f}ms (>= 200ms)")

    def test_05_pump_heartbeat_timeout_and_echo_loss_trigger_proactive_degradation(self):
        """Watchdog proactively degrades on both pump heartbeat stall and synthetic SendInput echo loss."""
        # Case A: Hook pump freezes and stops acknowledging WM_BRAKE_HEARTBEAT
        env_stall = _FakeHookPumpEnv()
        env_stall.stall_pump = True
        aborted_a: list[str] = []
        degraded_a: list[dict] = []
        mon_a = COOP.PhysicalBrakeMonitor(
            input_tag=0xABCD,
            on_abort=aborted_a.append,
            on_degrade=degraded_a.append,
            user32=env_stall.user32,
            kernel32=env_stall.kernel32,
            poll_interval_sec=0.015,
            heartbeat_interval_sec=0.025,
            heartbeat_timeout_sec=0.075,
        )
        mon_a.start()
        try:
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and mon_a.hook_healthy:
                time.sleep(0.01)
            self.assertFalse(mon_a.hook_healthy)
            self.assertEqual(mon_a.brake_mode, COOP.BRAKE_MODE_FALLBACK_POLLING)
            self.assertEqual(len(degraded_a), 1)
            self.assertEqual(degraded_a[0]["degradedReason"], "hook_heartbeat_timeout")
            self.assertTrue(degraded_a[0]["brakeDegradedWarning"])

            # Once degraded, user Esc still aborts in < 200ms
            t0 = time.monotonic()
            env_stall.silently_unhooked = True
            env_stall.inject_user_key(COOP._VK_ESCAPE)
            deadline2 = time.monotonic() + 0.5
            while time.monotonic() < deadline2 and not aborted_a:
                time.sleep(0.005)
            abort_ms = (time.monotonic() - t0) * 1000.0
            self.assertEqual(aborted_a, ["physical_key_esc"])
            self.assertLess(abort_ms, 200.0)
        finally:
            mon_a.stop()

        # Case B: Synthetic SendInput gets zero hook echoes -> hook_echo_lost degradation
        env_echo = _FakeHookPumpEnv()
        env_echo.drop_synthetic_echo = True
        degraded_b: list[dict] = []
        mon_b = COOP.PhysicalBrakeMonitor(
            input_tag=0xBEEF,
            on_abort=lambda _r: None,
            on_degrade=degraded_b.append,
            user32=env_echo.user32,
            kernel32=env_echo.kernel32,
            poll_interval_sec=0.015,
            heartbeat_interval_sec=0.030,
            heartbeat_timeout_sec=0.250,
            echo_timeout_sec=0.060,
        )
        mon_b.start()
        try:
            mon_b.begin_synthetic_input("mouse", expected_cursor=(500, 400))
            mon_b.end_synthetic_input("mouse", sent_ok=True, expected_cursor=(500, 400))
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and mon_b.hook_healthy:
                time.sleep(0.01)
            self.assertFalse(mon_b.hook_healthy)
            self.assertEqual(mon_b.brake_mode, COOP.BRAKE_MODE_FALLBACK_POLLING)
            self.assertEqual(degraded_b[0]["degradedReason"], "hook_echo_lost")
        finally:
            mon_b.stop()

    def test_06_fallback_polling_ignores_modots_own_synthetic_mouse_and_escape_steps(self):
        """In fallback_polling mode, Modot's own mouse move/click and synthetic Esc keypress complete with zero false aborts."""
        env = _FakeHookPumpEnv()
        env.fail_mouse_hook = True
        env.fail_kb_hook = True
        eng = self._make_engine()

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 1280, 800]):
            res = eng.act_input(
                hwnd=7001,
                steps=[
                    {"action": "move", "x": 200, "y": 240},
                    {"action": "click_at", "x": 320, "y": 260},
                    {"action": "keypress", "key": "esc"},
                    {"action": "wait_ms", "ms": 80},
                ],
                relative_to_window=True,
                check_active_user_input=False,
                enable_physical_brake=True,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["completedStepIndex"], 4)
        self.assertEqual(res["brakeMode"], COOP.BRAKE_MODE_FALLBACK_POLLING)
        self.assertFalse(res["hookHealthy"])
        self.assertTrue(res.get("brakeDegradedWarning"))


@unittest.skipUnless(sys.platform == "win32", "Windows M2-5 IME awareness tests")
class Batch17ImeAwarenessTests(unittest.TestCase):
    """M2-5: Cross-process CJK IME detection, temporary English switch, and unconditional restore."""

    def _make_engine(self) -> DH.DesktopHelperEngine:
        eng = DH.DesktopHelperEngine.__new__(DH.DesktopHelperEngine)
        eng._self_elevated = False
        eng._snapshots = {}
        eng._overlay = None
        eng._hud = None
        eng._cursor = None
        eng._coop = None
        return eng

    def test_07_chinese_ime_switches_to_english_before_hotkeys_and_single_letter_then_restores(self):
        """With Chinese IME open+native (0x0401), ctrl+c / ctrl+s / ctrl+a / single letter switch to English before SendInput and restore after."""
        for key_spec, expected_vks in (
            ("ctrl+c", [WC.VK_MAP["ctrl"], WC.VK_MAP["c"]]),
            ("ctrl+s", [WC.VK_MAP["ctrl"], WC.VK_MAP["s"]]),
            ("ctrl+a", [WC.VK_MAP["ctrl"], WC.VK_MAP["a"]]),
            ("k", [WC.VK_MAP["k"]]),
        ):
            with self.subTest(key=key_spec):
                env = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
                eng = self._make_engine()

                with patch.object(DH, "_user32", env.user32), \
                     patch.object(IA, "_imm32", env.imm32), \
                     patch.object(DH, "_is_process_elevated", return_value=False), \
                     patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                    res = eng.act_input(
                        hwnd=7001,
                        steps=[{"action": "keypress", "key": key_spec}],
                        check_active_user_input=False,
                        enable_physical_brake=False,
                    )

                self.assertTrue(res["ok"], res)
                self.assertTrue(res.get("imeSwitchedForKeys"))

                # Every keystroke was delivered while IME was closed and non-native English!
                self.assertEqual(len(env.sent_keys), len(expected_vks) * 2)
                for vk, _scan, _up, open_at_send, conv_at_send in env.sent_keys:
                    self.assertIn(vk, expected_vks)
                    self.assertEqual(open_at_send, 0, f"IME must be closed when sending {key_spec}")
                    self.assertEqual(conv_at_send & IA.IME_CMODE_NATIVE, 0, f"IME native bit must be cleared for {key_spec}")
                    self.assertEqual(conv_at_send, 0x0400)  # Preserved non-CJK bits

                # After completion, exact original Chinese IME state is restored!
                self.assertEqual(env.open_status, 1)
                self.assertEqual(env.conversion_mode, 0x0401)

                # Verify exact timeline ordering: SET(English) -> all SendKey -> SET(restore)
                first_key_idx = next(i for i, e in enumerate(env.timeline) if e[0] == "SendKey")
                last_key_idx = max(i for i, e in enumerate(env.timeline) if e[0] == "SendKey")
                before_sets = [e for e in env.timeline[:first_key_idx] if e[0] in ("IMC_SETOPENSTATUS", "IMC_SETCONVERSIONMODE")]
                after_sets = [e for e in env.timeline[last_key_idx + 1:] if e[0] in ("IMC_SETOPENSTATUS", "IMC_SETCONVERSIONMODE")]
                self.assertEqual(before_sets, [("IMC_SETCONVERSIONMODE", 0x0400), ("IMC_SETOPENSTATUS", 0)])
                self.assertEqual(after_sets, [("IMC_SETOPENSTATUS", 1), ("IMC_SETCONVERSIONMODE", 0x0401)])

                # Every SendMessageTimeoutW call used SMTO_ABORTIFHUNG and bounded timeout <= 120ms
                self.assertTrue(env.ime_timeouts)
                for flags, timeout_ms in env.ime_timeouts:
                    self.assertEqual(flags, WC.SMTO_ABORTIFHUNG)
                    self.assertLessEqual(timeout_ms, 120)

    def test_08_cjk_layouts_tw_jp_kr_all_detected_and_switched(self):
        """Traditional Chinese (0x0404), Japanese (0x0411), and Korean (0x0412) layouts all trigger IME protection."""
        for hkl, conv_in in (
            (0x04040404, IA.IME_CMODE_NATIVE),
            (0x04110411, IA.IME_CMODE_NATIVE | IA.IME_CMODE_FULLSHAPE),
            (0x04120412, IA.IME_CMODE_NATIVE),
        ):
            with self.subTest(hkl=hex(hkl)):
                self.assertTrue(IA._is_cjk_keyboard_layout(hkl))
                env = _FakeImeEnv(hkl=hkl, open_status=1, conversion_mode=conv_in)
                with IA._temporary_english_ime(7001, user32=env.user32, imm32=env.imm32) as info:
                    self.assertTrue(info["switched"])
                    self.assertEqual(env.open_status, 0)
                    self.assertEqual(env.conversion_mode & (IA.IME_CMODE_NATIVE | IA.IME_CMODE_FULLSHAPE), 0)
                self.assertEqual(env.open_status, 1)
                self.assertEqual(env.conversion_mode, conv_in)

    def test_09_ime_unconditionally_restored_on_exception_send_failure_or_focus_loss(self):
        """Original Chinese IME state is unconditionally restored even when SendInput raises, fails, or focus is lost."""
        # Case A: Context manager body raises RuntimeError
        env_exc = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0409)
        with self.assertRaises(RuntimeError):
            with IA._temporary_english_ime(7001, user32=env_exc.user32, imm32=env_exc.imm32):
                self.assertEqual(env_exc.open_status, 0)
                self.assertEqual(env_exc.conversion_mode, 0x0400)
                raise RuntimeError("boom during key send")
        self.assertEqual(env_exc.open_status, 1)
        self.assertEqual(env_exc.conversion_mode, 0x0409)

        # Case B: SendInput raises inside act_input keypress
        env_send_exc = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        env_send_exc.raise_on_send_input = OSError("injected SendInput failure")
        eng = self._make_engine()
        with patch.object(DH, "_user32", env_send_exc.user32), \
             patch.object(IA, "_imm32", env_send_exc.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            with self.assertRaises(OSError):
                eng.act_input(
                    hwnd=7001,
                    steps=[{"action": "keypress", "key": "ctrl+s"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
        self.assertEqual(env_send_exc.open_status, 1)
        self.assertEqual(env_send_exc.conversion_mode, 0x0401)

        # Case C: Focus switches away mid-hotkey (target_focus_lost) -> modifier released AND IME restored
        env_focus = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        env_focus.lose_focus_after_first_key = True
        with patch.object(DH, "_user32", env_focus.user32), \
             patch.object(IA, "_imm32", env_focus.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = eng.act_input(
                hwnd=7001,
                steps=[{"action": "keypress", "key": "ctrl+c"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "target_focus_lost")
        self.assertEqual(env_focus.open_status, 1)
        self.assertEqual(env_focus.conversion_mode, 0x0401)
        # Keyup of ctrl happened while IME was still English (before restore)
        self.assertEqual([(vk, up) for vk, _, up, _, _ in env_focus.sent_keys], [(WC.VK_MAP["ctrl"], False), (WC.VK_MAP["ctrl"], True)])
        self.assertEqual(env_focus.sent_keys[-1][3], 0)

    def test_10_already_english_ime_performs_zero_set_writes(self):
        """English layout, closed IME, or open-but-alphanumeric IME all perform ZERO IMC_SET* writes."""
        cases = [
            ("en_us_layout", dict(hkl=0x04090409, open_status=1, conversion_mode=0x0401)),
            ("cjk_closed_ime", dict(hkl=0x08040804, open_status=0, conversion_mode=0x0401)),
            ("cjk_open_english_mode", dict(hkl=0x08040804, open_status=1, conversion_mode=0x0400)),
        ]
        for label, cfg in cases:
            with self.subTest(case=label):
                env = _FakeImeEnv(**cfg)
                eng = self._make_engine()
                with patch.object(DH, "_user32", env.user32), \
                     patch.object(IA, "_imm32", env.imm32), \
                     patch.object(DH, "_is_process_elevated", return_value=False), \
                     patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                    res = eng.act_input(
                        hwnd=7001,
                        steps=[{"action": "keypress", "key": "ctrl+c"}, {"action": "keypress", "key": "a"}],
                        check_active_user_input=False,
                        enable_physical_brake=False,
                    )
                self.assertTrue(res["ok"], res)
                self.assertEqual(env.ime_set_calls, [], f"{label} must perform 0 IMC_SET* calls")
                self.assertNotIn("imeSwitchedForKeys", res)

    def test_11_unicode_type_text_bypasses_ime_while_paste_ctrl_v_protects_hotkey(self):
        """Regular Unicode type_text makes 0 IMC_SET* calls; paste_text protects its Ctrl+V chord and restores IME."""
        # 1. Unicode type_text (keys) bypasses IME completely
        env_type = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        eng = self._make_engine()
        with patch.object(DH, "_user32", env_type.user32), \
             patch.object(IA, "_imm32", env_type.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res_t = eng.act_input(
                hwnd=7001,
                steps=[{"action": "type_text", "text": "你好", "input_method": "keys"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_t["ok"], res_t)
        self.assertEqual(env_type.ime_set_calls, [])
        self.assertEqual([scan for vk, scan, up, _, _ in env_type.sent_keys if not up], [ord("你"), ord("好")])

        # 2. paste_text protects its internal Ctrl+V chord with IME switch + restore
        env_paste = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        clip_store = {"val": "orig"}
        with patch.object(DH, "_user32", env_paste.user32), \
             patch.object(IA, "_imm32", env_paste.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
             patch.object(DH, "_clipboard_get_text", side_effect=lambda: clip_store["val"]), \
             patch.object(DH, "_clipboard_set_text", side_effect=lambda s: (clip_store.__setitem__("val", s), True)[1]):
            res_p = eng.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "中文长文本粘贴测试"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_p["ok"], res_p)
        self.assertTrue(res_p.get("imeSwitchedForKeys"))
        self.assertEqual(env_paste.open_status, 1)
        self.assertEqual(env_paste.conversion_mode, 0x0401)
        # Ctrl+V sent while IME was off
        for _vk, _scan, _up, open_at_send, conv_at_send in env_paste.sent_keys:
            self.assertEqual(open_at_send, 0)
            self.assertEqual(conv_at_send & IA.IME_CMODE_NATIVE, 0)

    def test_12_graceful_noop_on_non_windows_missing_imm32_or_hung_window(self):
        """Gracefully no-ops on non-Windows, when imm32 is unavailable, or when target window hangs."""
        # Non-Windows no-op
        env = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        with patch.object(IA, "IS_WINDOWS", False):
            with IA._temporary_english_ime(7001, user32=env.user32, imm32=env.imm32) as info:
                self.assertFalse(info["supported"])
                self.assertFalse(info["switched"])
        self.assertEqual(env.ime_set_calls, [])
        self.assertEqual(env.timeline, [])

        # Missing imm32 no-op
        eng = self._make_engine()
        with patch.object(DH, "_user32", env.user32), \
             patch.object(IA, "_imm32", None), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res_no_imm = eng.act_input(
                hwnd=7001,
                steps=[{"action": "keypress", "key": "ctrl+s"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_no_imm["ok"], res_no_imm)
        self.assertEqual(env.ime_set_calls, [])

        # Hung window (SendMessageTimeoutW returns 0) -> bounded, non-blocking, graceful no-op
        env_hung = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401, hung_window=True)
        with patch.object(DH, "_user32", env_hung.user32), \
             patch.object(IA, "_imm32", env_hung.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res_hung = eng.act_input(
                hwnd=7001,
                steps=[{"action": "keypress", "key": "ctrl+c"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_hung["ok"], res_hung)
        self.assertEqual(env_hung.ime_set_calls, [])
        self.assertTrue(all(f == WC.SMTO_ABORTIFHUNG and t <= 120 for f, t in env_hung.ime_timeouts))

        # OpenStatus=1 works while GetConversionMode fails -> falls back to openStatus toggle & restore
        env_open_only = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401, fail_get_conv=True)
        with patch.object(DH, "_user32", env_open_only.user32), \
             patch.object(IA, "_imm32", env_open_only.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res_open = eng.act_input(
                hwnd=7001,
                steps=[{"action": "keypress", "key": "ctrl+a"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_open["ok"], res_open)
        self.assertEqual(env_open_only.open_status, 1)
        self.assertEqual(env_open_only.ime_set_calls, [(IA.IMC_SETOPENSTATUS, 0), (IA.IMC_SETOPENSTATUS, 1)])

        # Bare control/navigation keys (enter/esc/right) do not trigger unnecessary IME switches
        env_ctrl = _FakeImeEnv(hkl=0x08040804, open_status=1, conversion_mode=0x0401)
        with patch.object(DH, "_user32", env_ctrl.user32), \
             patch.object(IA, "_imm32", env_ctrl.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res_nav = eng.act_input(
                hwnd=7001,
                steps=[
                    {"action": "keypress", "key": "enter"},
                    {"action": "keypress", "key": "right"},
                    {"action": "keypress", "key": "esc"},
                ],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res_nav["ok"], res_nav)
        self.assertEqual(env_ctrl.ime_set_calls, [])

    def test_13_act_input_and_background_wheel_invalidate_uia_tree_cache(self):
        """Host input mutations and verified background wheel invalidate _uia_tree_cache[hwnd] without evicting other windows."""
        env = _FakeImeEnv(hkl=0x04090409, open_status=0, conversion_mode=0)
        eng = self._make_engine()
        eng._uia_tree_cache = {
            7001: {"cachedAt": time.monotonic(), "controls": [{"elementId": "el_0"}]},
            8002: {"cachedAt": time.monotonic(), "controls": [{"elementId": "el_9"}]},
        }

        with patch.object(DH, "_user32", env.user32), \
             patch.object(IA, "_imm32", env.imm32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = eng.act_input(
                hwnd=7001,
                steps=[{"action": "keypress", "key": "enter"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res["ok"], res)
        self.assertNotIn(7001, eng._uia_tree_cache)
        self.assertIn(8002, eng._uia_tree_cache)

        # Verified background wheel scroll invalidates target hwnd cache only when frame actually changed
        import io
        from PIL import Image

        def _make_png(rgb):
            buf = io.BytesIO()
            Image.new("RGB", (120, 80), rgb).save(buf, format="PNG")
            return buf.getvalue()

        png_a = _make_png((20, 20, 20))
        png_b = _make_png((220, 220, 220))
        eng._uia_tree_cache[7001] = {"cachedAt": time.monotonic(), "controls": [{"elementId": "el_0"}]}
        frames = [
            dict(ok=True, frameHash="0" * 64, cropOrigin=[0, 0], _orig_png=png_a),
            dict(ok=True, frameHash="f" * 64, cropOrigin=[0, 0], _orig_png=png_b),
        ]
        idx = {"n": 0}
        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 120, 80]), \
             patch.object(DH, "_window_class", return_value="Notepad"), \
             patch.object(DH, "_window_title", return_value="Notepad"), \
             patch.object(COOP, "send_background_wheel", return_value=True), \
             patch.object(IA.time, "sleep", side_effect=lambda _s: None), \
             patch.object(eng, "_capture_single_window_png", side_effect=lambda *a, **kw: dict(frames[min(idx.__setitem__("n", idx["n"] + 1) or idx["n"] - 1, 1)])):
            res_sw = eng._scroll_background_wheel_verified(7001, direction="down", settle_ms=50)
        self.assertTrue(res_sw["ok"], res_sw)
        self.assertNotIn(7001, eng._uia_tree_cache)
        self.assertIn(8002, eng._uia_tree_cache)


if __name__ == "__main__":
    unittest.main(verbosity=2)
