#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Batch 14 M1-6 unit tests: multi-format clipboard backup/restore, Windows privacy
markers, safe restore timing & sequence guards, UIA/WM_GETTEXT readback priority,
and strict Ctrl+C prohibition on terminal/console window classes.

All Win32 clipboard, window, and COM UIA calls are mocked in-memory so tests run
deterministically without touching the host system clipboard.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from pathlib import Path
import struct
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_helper as DH
from loop.desktop_cu import win32_core as WC


class _FakeWin32ClipboardEnv:
    """In-memory Win32 clipboard + window mock backed by real ctypes buffers.

    Never touches the real OS clipboard while exercising real ctypes.memmove,
    ctypes.string_at, ctypes.wstring_at, GlobalAlloc/Lock/Unlock/Size/Free,
    EnumClipboardFormats, RegisterClipboardFormatW, and GetClipboardSequenceNumber.
    """

    def __init__(self) -> None:
        self._next_handle = 0x200000
        self._allocs: dict[int, ctypes.Array] = {}
        self._freed: set[int] = set()
        self._locked: set[int] = set()

        self.is_open = False
        self.seq = 100
        self.formats: dict[int, int] = {}  # fmt_id -> handle (or 0 for delayed-render null)
        self.non_hglobal_handles: set[int] = set()
        self.registered_names: dict[str, int] = {}
        self._next_reg_fmt = 0xC100

        # Configurable simulation hooks
        self.fail_open_times = 0
        self.open_owner_sequence: list[int] = []
        self.open_clipboard_calls = 0
        self.empty_clipboard_calls = 0
        self.write_snapshots: list[dict[int, bytes]] = []

        # Window / input simulation
        self.fg_hwnd = 7001
        self.window_classes: dict[int, str] = {}
        self.window_pids: dict[int, tuple[int, int]] = {}  # hwnd -> (tid, pid)
        self.ancestors: dict[int, int] = {}  # child -> root
        self.children: set[tuple[int, int]] = set()  # (parent, child)
        self.thread_focus: dict[int, int] = {}  # tid -> focused_hwnd
        self.window_styles: dict[int, int] = {}
        self.edit_texts: dict[int, str] = {}
        self.richedit_modes: dict[int, int] = {}

        self.sent_vks: list[tuple[int, bool]] = []
        self.on_ctrl_v = None
        self.on_ctrl_c = None
        self._ctrl_down = False

        self.kernel32 = self._build_kernel32()
        self.user32 = self._build_user32()

    # ---- Test helpers to seed/inspect clipboard bytes cleanly ----

    def register_format(self, name: str) -> int:
        if name not in self.registered_names:
            self.registered_names[name] = self._next_reg_fmt
            self._next_reg_fmt += 1
        return self.registered_names[name]

    def _alloc_raw(self, data: bytes) -> int:
        h = self._next_handle
        self._next_handle += 1
        buf = (ctypes.c_ubyte * max(1, len(data)))()
        if data:
            ctypes.memmove(ctypes.addressof(buf), data, len(data))
        self._allocs[h] = buf
        return h

    def seed_formats(self, items: list[tuple[int, bytes | None]], *, bump_seq: bool = True) -> None:
        self.formats.clear()
        self.non_hglobal_handles.clear()
        for fmt, raw in items:
            if raw is None:
                # Delayed-render format returning NULL handle
                self.formats[int(fmt)] = 0
            else:
                self.formats[int(fmt)] = self._alloc_raw(raw)
        if bump_seq:
            self.seq += 1

    def seed_non_hglobal_format(self, fmt: int, fake_gdi_handle: int = 0x999001) -> None:
        self.formats[int(fmt)] = fake_gdi_handle
        self.non_hglobal_handles.add(fake_gdi_handle)

    def snapshot_bytes(self) -> dict[int, bytes]:
        out: dict[int, bytes] = {}
        for fmt, h in self.formats.items():
            if h in self._allocs:
                buf = self._allocs[h]
                out[fmt] = ctypes.string_at(ctypes.addressof(buf), ctypes.sizeof(buf))
        return out

    def get_unicode_text(self) -> str | None:
        raw = self.snapshot_bytes().get(WC.CF_UNICODETEXT)
        if raw is None:
            return None
        return raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]

    def set_external_text(self, text: str) -> int:
        raw = text.encode("utf-16-le") + b"\x00\x00"
        self.seed_formats([(WC.CF_UNICODETEXT, raw)], bump_seq=True)
        return self.seq

    def ctrl_c_sent(self) -> bool:
        ctrl_down = False
        for vk, up in self.sent_vks:
            if vk == WC.VK_MAP["ctrl"]:
                ctrl_down = not up
            elif not up and ctrl_down and vk == WC.VK_MAP["c"]:
                return True
        return False

    def ctrl_a_sent(self) -> bool:
        ctrl_down = False
        for vk, up in self.sent_vks:
            if vk == WC.VK_MAP["ctrl"]:
                ctrl_down = not up
            elif not up and ctrl_down and vk == WC.VK_MAP["a"]:
                return True
        return False

    def enter_sent(self) -> bool:
        return (WC.VK_MAP["enter"], False) in self.sent_vks

    def _build_kernel32(self):
        env = self

        class FakeKernel32:
            def GlobalAlloc(self, _flags, size):
                h = env._next_handle
                env._next_handle += 1
                env._allocs[h] = (ctypes.c_ubyte * max(1, int(size)))()
                return h

            def GlobalSize(self, handle):
                if handle in env.non_hglobal_handles:
                    raise AssertionError(f"GlobalSize must not be called on non-HGLOBAL handle {handle:#x}")
                buf = env._allocs.get(int(handle or 0))
                return ctypes.sizeof(buf) if buf is not None else 0

            def GlobalLock(self, handle):
                if handle in env.non_hglobal_handles:
                    raise AssertionError(f"GlobalLock must not be called on non-HGLOBAL handle {handle:#x}")
                buf = env._allocs.get(int(handle or 0))
                if buf is None:
                    return 0
                env._locked.add(int(handle))
                return ctypes.addressof(buf)

            def GlobalUnlock(self, handle):
                env._locked.discard(int(handle))
                return 1

            def GlobalFree(self, handle):
                h = int(handle or 0)
                env._allocs.pop(h, None)
                env._freed.add(h)
                return 0

        return FakeKernel32()

    def _build_user32(self):
        env = self

        class FakeUser32:
            def OpenClipboard(self, _hwnd):
                env.open_clipboard_calls += 1
                if env.fail_open_times > 0:
                    env.fail_open_times -= 1
                    return 0
                env.is_open = True
                return 1

            def CloseClipboard(self):
                if env.is_open:
                    env.write_snapshots.append(env.snapshot_bytes())
                env.is_open = False
                return 1

            def EmptyClipboard(self):
                if not env.is_open:
                    return 0
                env.empty_clipboard_calls += 1
                env.formats.clear()
                env.non_hglobal_handles.clear()
                env.seq += 1
                return 1

            def EnumClipboardFormats(self, fmt):
                if not env.is_open:
                    return 0
                keys = list(env.formats.keys())
                if fmt == 0:
                    return keys[0] if keys else 0
                try:
                    idx = keys.index(int(fmt))
                except ValueError:
                    return 0
                return keys[idx + 1] if idx + 1 < len(keys) else 0

            def IsClipboardFormatAvailable(self, fmt):
                return 1 if int(fmt) in env.formats else 0

            def GetClipboardData(self, fmt):
                if not env.is_open:
                    return 0
                return env.formats.get(int(fmt), 0)

            def SetClipboardData(self, fmt, handle):
                if not env.is_open:
                    return 0
                env.formats[int(fmt)] = int(handle)
                env.seq += 1
                return int(handle)

            def RegisterClipboardFormatW(self, name):
                return env.register_format(str(name))

            def GetClipboardSequenceNumber(self):
                return env.seq

            def GetOpenClipboardWindow(self):
                if env.open_owner_sequence:
                    return env.open_owner_sequence.pop(0)
                return 0

            def IsWindow(self, _hwnd):
                return 1

            def IsIconic(self, _hwnd):
                return 0

            def GetForegroundWindow(self):
                return env.fg_hwnd

            def GetCursorPos(self, _pt_ref):
                return 1

            def GetWindowThreadProcessId(self, hwnd, pid_ptr):
                tid, pid = env.window_pids.get(int(hwnd), (0, 0))
                if pid_ptr is not None:
                    pid_ptr._obj.value = pid
                return tid

            def GetClassNameW(self, hwnd, buf, buf_len):
                cls = env.window_classes.get(int(hwnd), "")
                buf.value = cls[: max(0, int(buf_len) - 1)]
                return len(buf.value)

            def GetAncestor(self, hwnd, _flag):
                return env.ancestors.get(int(hwnd), int(hwnd))

            def IsChild(self, parent, child):
                return 1 if (int(parent), int(child)) in env.children else 0

            def GetGUIThreadInfo(self, tid, gti_ref):
                focus_h = env.thread_focus.get(int(tid), 0)
                if not focus_h:
                    return 0
                gti_ref._obj.hwndFocus = focus_h
                return 1

            def GetWindowLongW(self, hwnd, _idx):
                return env.window_styles.get(int(hwnd), 0)

            def SendMessageTimeoutW(self, hwnd, msg, wparam, lparam, _flags, _timeout, res_ptr):
                h = int(hwnd)
                if msg == WC.WM_GETTEXTLENGTH:
                    if h not in env.edit_texts:
                        return 0
                    res_ptr._obj.value = len(env.edit_texts[h])
                    return 1
                if msg == WC.WM_GETTEXT:
                    if h not in env.edit_texts:
                        return 0
                    txt = env.edit_texts[h]
                    max_chars = max(0, int(wparam) - 1)
                    clipped = txt[:max_chars]
                    raw = (clipped + "\x00").encode("utf-16-le")
                    ctypes.memmove(int(lparam), raw, len(raw))
                    res_ptr._obj.value = len(clipped)
                    return 1
                if msg == WC.EM_GETTEXTMODE:
                    res_ptr._obj.value = env.richedit_modes.get(h, 0)
                    return 1
                return 0

            def SendInput(self, count, ptr, _size):
                inp = ptr._obj
                if inp.type == WC.INPUT_KEYBOARD:
                    vk = int(inp.u.ki.wVk)
                    up = bool(inp.u.ki.dwFlags & WC.KEYEVENTF_KEYUP)
                    env.sent_vks.append((vk, up))
                    if vk == WC.VK_MAP["ctrl"]:
                        env._ctrl_down = not up
                    elif not up and env._ctrl_down and vk == WC.VK_MAP["v"]:
                        if env.on_ctrl_v is not None:
                            env.on_ctrl_v(env)
                    elif not up and env._ctrl_down and vk == WC.VK_MAP["c"]:
                        if env.on_ctrl_c is not None:
                            env.on_ctrl_c(env)
                return count

        return FakeUser32()


@unittest.skipUnless(sys.platform == "win32", "Windows Win32 clipboard and UIA safety tests")
class Batch14ClipboardAndReadbackTests(unittest.TestCase):
    def setUp(self):
        self.engine = DH.DesktopHelperEngine()
        self.addCleanup(self.engine.close)

    def test_01_multiformat_backup_and_restore_preserves_dib_hdrop_rtf_text_byte_for_byte(self):
        """Multi-format clipboard (Unicode text + CF_DIB + CF_HDROP + custom RTF) is restored byte-for-byte after paste."""
        env = _FakeWin32ClipboardEnv()
        rtf_fmt = env.register_format("Rich Text Format")
        html_fmt = env.register_format("HTML Format")

        orig_unicode = "original clipboard text 你好🚀".encode("utf-16-le") + b"\x00\x00"
        orig_ansi = b"original clipboard ansi\x00"
        orig_dib = struct.pack("<IiiHHIIiiII", 40, 2, 2, 1, 24, 0, 16, 0, 0, 0, 0) + bytes(range(16))
        orig_dibv5 = struct.pack("<IiiHHIIiiII", 124, 2, 2, 1, 32, 3, 16, 0, 0, 0, 0) + (b"\xAB" * 100)
        # Minimal DROPFILES header (20 bytes) + double-null-terminated UTF-16LE file path
        orig_hdrop = struct.pack("<IiiII", 20, 0, 0, 0, 1) + r"C:\demo\sample.png".encode("utf-16-le") + b"\x00\x00\x00\x00"
        orig_rtf = br"{\rtf1\ansi {\b Hello} world}\x00"
        orig_html = b"Version:0.9\r\n<b>Hello</b>\x00"

        env.seed_formats([
            (WC.CF_UNICODETEXT, orig_unicode),
            (WC.CF_TEXT, orig_ansi),
            (WC.CF_DIB, orig_dib),
            (WC.CF_DIBV5, orig_dibv5),
            (WC.CF_HDROP, orig_hdrop),
            (rtf_fmt, orig_rtf),
            (html_fmt, orig_html),
        ])

        pasted_capture: dict[str, object] = {}

        def _on_ctrl_v(e: _FakeWin32ClipboardEnv):
            pasted_capture["text"] = e.get_unicode_text()
            pasted_capture["formats"] = e.snapshot_bytes()

        env.on_ctrl_v = _on_ctrl_v
        env.window_classes[7001] = "Notepad"

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = self.engine.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "secret-token-value-12345"}],
                relative_to_window=True,
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res.get("inputMethodUsed"), "paste")
        self.assertEqual(pasted_capture["text"], "secret-token-value-12345")

        # Verify ALL original formats were restored byte-for-byte in exact order
        restored = env.snapshot_bytes()
        self.assertEqual(list(restored.keys()), [
            WC.CF_UNICODETEXT, WC.CF_TEXT, WC.CF_DIB, WC.CF_DIBV5, WC.CF_HDROP, rtf_fmt, html_fmt,
        ])
        self.assertEqual(restored[WC.CF_UNICODETEXT], orig_unicode)
        self.assertEqual(restored[WC.CF_TEXT], orig_ansi)
        self.assertEqual(restored[WC.CF_DIB], orig_dib)
        self.assertEqual(restored[WC.CF_DIBV5], orig_dibv5)
        self.assertEqual(restored[WC.CF_HDROP], orig_hdrop)
        self.assertEqual(restored[rtf_fmt], orig_rtf)
        self.assertEqual(restored[html_fmt], orig_html)
        self.assertEqual(len(env._locked), 0)

    def test_02_non_hglobal_delayed_render_empty_and_memory_cap_handled_safely(self):
        """Non-HGLOBAL handles (CF_BITMAP/CF_ENHMETAFILE/CF_PALETTE), NULL delayed-render, and oversized blobs are skipped safely."""
        env = _FakeWin32ClipboardEnv()
        big_fmt = env.register_format("LargeCustomBlob")
        small_rtf = env.register_format("Rich Text Format")
        delayed_fmt = env.register_format("DelayedRenderFormat")

        small_text = "keep me".encode("utf-16-le") + b"\x00\x00"
        small_rtf_bytes = br"{\rtf1 ok}"
        huge_blob = b"X" * 4096

        env.seed_formats([
            (WC.CF_UNICODETEXT, small_text),
            (delayed_fmt, None),          # delayed render NULL handle
            (big_fmt, huge_blob),         # exceeds 1024-byte test cap
            (small_rtf, small_rtf_bytes), # should STILL be captured after skipping huge_blob
        ])
        env.seed_non_hglobal_format(WC.CF_BITMAP, 0x990001)
        env.seed_non_hglobal_format(WC.CF_ENHMETAFILE, 0x990002)
        env.seed_non_hglobal_format(WC.CF_PALETTE, 0x990003)
        env.seed_non_hglobal_format(WC.CF_METAFILEPICT, 0x990004)
        env.seed_non_hglobal_format(WC.CF_GDIOBJFIRST + 5, 0x990005)
        env.seed_non_hglobal_format(WC.CF_PRIVATEFIRST + 2, 0x990006)

        snap = WC.clipboard_backup(user32=env.user32, kernel32=env.kernel32, max_bytes=1024)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertTrue(snap["truncated"])
        captured_ids = [fmt for fmt, _ in snap["formats"]]
        self.assertEqual(captured_ids, [WC.CF_UNICODETEXT, small_rtf])
        self.assertEqual(dict(snap["formats"])[WC.CF_UNICODETEXT], small_text)
        self.assertEqual(dict(snap["formats"])[small_rtf], small_rtf_bytes)
        for skipped_fmt in (
            WC.CF_BITMAP, WC.CF_ENHMETAFILE, WC.CF_PALETTE, WC.CF_METAFILEPICT,
            WC.CF_GDIOBJFIRST + 5, WC.CF_PRIVATEFIRST + 2, delayed_fmt, big_fmt,
        ):
            self.assertIn(skipped_fmt, snap["skippedFormats"])

        # Empty original clipboard -> restored to empty after paste so secret is not left behind
        env_empty = _FakeWin32ClipboardEnv()
        env_empty.seed_formats([])
        env_empty.window_classes[7001] = "Notepad"
        with patch.object(DH, "_user32", env_empty.user32), \
             patch.object(DH, "_kernel32", env_empty.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = self.engine.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "ephemeral-secret"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(env_empty.snapshot_bytes(), {})

    def test_03_privacy_markers_written_on_paste(self):
        """Writing paste text registers and sets ExcludeClipboardContentFromMonitorProcessing, CanIncludeInClipboardHistory=0, CanUploadToCloudClipboard=0."""
        env = _FakeWin32ClipboardEnv()
        env.seed_formats([(WC.CF_UNICODETEXT, "before".encode("utf-16-le") + b"\x00\x00")])
        env.window_classes[7001] = "Notepad"

        mid_paste_formats: dict[int, bytes] = {}

        def _capture_on_paste(e: _FakeWin32ClipboardEnv):
            mid_paste_formats.update(e.snapshot_bytes())

        env.on_ctrl_v = _capture_on_paste

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = self.engine.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "pasted-credential-value"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertTrue(res["ok"], res)
        fmt_exclude = env.registered_names.get(WC.CLIPBOARD_PRIVACY_FORMAT_EXCLUDE_MONITOR)
        fmt_history = env.registered_names.get(WC.CLIPBOARD_PRIVACY_FORMAT_HISTORY)
        fmt_cloud = env.registered_names.get(WC.CLIPBOARD_PRIVACY_FORMAT_CLOUD)
        self.assertIsNotNone(fmt_exclude)
        self.assertIsNotNone(fmt_history)
        self.assertIsNotNone(fmt_cloud)

        # All 3 privacy formats must be present on the clipboard at the moment Ctrl+V pastes
        self.assertIn(fmt_exclude, mid_paste_formats)
        self.assertIn(fmt_history, mid_paste_formats)
        self.assertIn(fmt_cloud, mid_paste_formats)
        self.assertGreaterEqual(len(mid_paste_formats[fmt_exclude]), 1)
        self.assertEqual(mid_paste_formats[fmt_history], struct.pack("<I", 0))
        self.assertEqual(mid_paste_formats[fmt_cloud], struct.pack("<I", 0))
        # Original clipboard restored cleanly afterwards
        self.assertEqual(env.get_unicode_text(), "before")

    def test_04_aborts_restore_when_clipboard_sequence_changed_externally(self):
        """If another app or the user copies something else after Modot's write, restore is aborted so external content is never overwritten."""
        env = _FakeWin32ClipboardEnv()
        env.seed_formats([(WC.CF_UNICODETEXT, "old-original".encode("utf-16-le") + b"\x00\x00")])
        env.window_classes[7001] = "Notepad"

        def _external_copy_during_paste(e: _FakeWin32ClipboardEnv):
            # Simulate user/app copying new text right after Ctrl+V fires
            e.set_external_text("user-newly-copied-text")

        env.on_ctrl_v = _external_copy_during_paste

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = self.engine.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "modot-pasted-text"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res.get("clipboardRestoreSkipped"), "clipboard_changed_externally")
        # User's newly copied text MUST remain intact!
        self.assertEqual(env.get_unicode_text(), "user-newly-copied-text")

        # Direct clipboard_restore check with mismatched expected_seq
        snap = {"formats": [(WC.CF_UNICODETEXT, "stale".encode("utf-16-le") + b"\x00\x00")]}
        empty_before = env.empty_clipboard_calls
        rest = WC.clipboard_restore(snap, user32=env.user32, kernel32=env.kernel32, expected_seq=env.seq - 1)
        self.assertTrue(rest["ok"])
        self.assertFalse(rest["restored"])
        self.assertEqual(rest["abortedReason"], "clipboard_changed_externally")
        self.assertEqual(env.empty_clipboard_calls, empty_before)
        self.assertEqual(env.get_unicode_text(), "user-newly-copied-text")

    def test_05_safe_restore_waits_for_clipboard_lock_and_retries_open(self):
        """Restore waits while GetOpenClipboardWindow is non-zero and retries OpenClipboard if target app momentarily locks it."""
        env = _FakeWin32ClipboardEnv()
        orig_dib = b"DIB_HEADER_AND_PIXELS_123456"
        env.seed_formats([(WC.CF_DIB, orig_dib)])
        env.window_classes[7001] = "Notepad"

        def _simulate_slow_consumer(e: _FakeWin32ClipboardEnv):
            # Target app holds clipboard open for 3 polls, then temporarily causes 2 OpenClipboard retries
            e.open_owner_sequence = [7001, 7001, 7001, 0]
            e.fail_open_times = 2

        env.on_ctrl_v = _simulate_slow_consumer

        with patch.object(DH, "_user32", env.user32), \
             patch.object(DH, "_kernel32", env.kernel32), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
            res = self.engine.act_input(
                hwnd=7001,
                steps=[{"action": "paste_text", "text": "hello-slow-app"}],
                check_active_user_input=False,
                enable_physical_brake=False,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(env.open_owner_sequence, [])
        self.assertEqual(env.fail_open_times, 0)
        self.assertEqual(env.snapshot_bytes().get(WC.CF_DIB), orig_dib)

    def test_06_verify_input_text_prioritizes_uia_value_pattern_without_ctrl_c(self):
        """UIA ValuePattern readback succeeds without sending Ctrl+A/Ctrl+C or touching clipboard; mismatch blocks Enter."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "Chrome_WidgetWin_1"
        env.window_pids[7001] = (11, 4242)
        env.seed_formats([(WC.CF_UNICODETEXT, "untouched".encode("utf-16-le") + b"\x00\x00")])

        FAKE_UIA = 0x1001
        FAKE_EL = 0x2001
        FAKE_VAL_PAT = 0x3001
        FAKE_BSTR = 0x4001
        state = {"value": "hello from uia value"}
        released: list[int] = []

        def fake_vtbl_call(ptr, slot, _restype, _argtypes, *args):
            if ptr == FAKE_UIA and slot == 8:  # GetFocusedElement
                args[0]._obj.value = FAKE_EL
                return 0
            if ptr == FAKE_EL and slot == 20:  # get_CurrentProcessId
                args[0]._obj.value = 4242
                return 0
            if ptr == FAKE_EL and slot == 36:  # get_CurrentNativeWindowHandle
                args[0]._obj.value = 0
                return 0
            if ptr == FAKE_EL and slot == 14:  # GetCurrentPatternAs
                if args[0] == WC.UIA_VALUE_PATTERN_ID:
                    args[2]._obj.value = FAKE_VAL_PAT
                    return 0
                return -2147467259
            if ptr == FAKE_VAL_PAT and slot == 4:  # get_CurrentValue
                args[0]._obj.value = FAKE_BSTR
                return 0
            return -2147467259

        def fake_bstr_to_str(bstr_ptr):
            return state["value"] if bstr_ptr == FAKE_BSTR else ""

        def fake_release(p):
            val = p.value if isinstance(p, ctypes.c_void_p) else int(p or 0)
            if val:
                released.append(val)

        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = FAKE_UIA
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_vtbl_call", side_effect=fake_vtbl_call), \
                 patch.object(DH, "_bstr_to_str", side_effect=fake_bstr_to_str), \
                 patch.object(DH, "_com_release", side_effect=fake_release), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res = self.engine.act_input(
                    hwnd=7001,
                    steps=[
                        {"action": "verify_input_text", "expected": "hello from uia value"},
                        {"action": "keypress", "key": "enter"},
                    ],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("inputVerified"))
            self.assertEqual(res.get("readbackMethod"), "uia_value")
            self.assertEqual(res.get("completedStepIndex"), 2)
            self.assertFalse(env.ctrl_a_sent())
            self.assertFalse(env.ctrl_c_sent())
            self.assertTrue(env.enter_sent())
            self.assertEqual(env.open_clipboard_calls, 0)
            self.assertIn(FAKE_EL, released)
            self.assertIn(FAKE_VAL_PAT, released)

            # Mismatch via UIA ValuePattern must block Enter without touching clipboard
            env.sent_vks.clear()
            state["value"] = "corrupted value"
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_vtbl_call", side_effect=fake_vtbl_call), \
                 patch.object(DH, "_bstr_to_str", side_effect=fake_bstr_to_str), \
                 patch.object(DH, "_com_release", side_effect=fake_release), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]), \
                 patch.object(WC.time, "sleep", side_effect=lambda _s: None):
                res_bad = self.engine.act_input(
                    hwnd=7001,
                    steps=[
                        {"action": "verify_input_text", "expected": "hello from uia value"},
                        {"action": "keypress", "key": "enter"},
                    ],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad.get("errorCode"), "input_verification_failed")
            self.assertEqual(res_bad.get("verificationReason"), "text_mismatch")
            self.assertEqual(res_bad.get("readbackMethod"), "uia_value")
            self.assertEqual(res_bad.get("actualText"), "corrupted value")
            self.assertFalse(env.ctrl_c_sent())
            self.assertFalse(env.enter_sent())
            self.assertEqual(env.open_clipboard_calls, 0)
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_07_verify_input_text_falls_back_to_uia_text_pattern_without_ctrl_c(self):
        """When ValuePattern is unavailable, UIA TextPattern::DocumentRange::GetText succeeds without Ctrl+A/Ctrl+C."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "Notepad"
        env.window_pids[7001] = (12, 5151)

        FAKE_UIA = 0x1002
        FAKE_EL = 0x2002
        FAKE_TEXT_PAT = 0x3002
        FAKE_RANGE = 0x3502
        FAKE_BSTR = 0x4002
        released: list[int] = []

        def fake_vtbl_call(ptr, slot, _restype, _argtypes, *args):
            if ptr == FAKE_UIA and slot == 8:
                args[0]._obj.value = FAKE_EL
                return 0
            if ptr == FAKE_EL and slot == 20:
                args[0]._obj.value = 5151
                return 0
            if ptr == FAKE_EL and slot == 36:
                args[0]._obj.value = 7001
                return 0
            if ptr == FAKE_EL and slot == 14:
                if args[0] == WC.UIA_TEXT_PATTERN_ID:
                    args[2]._obj.value = FAKE_TEXT_PAT
                    return 0
                return -2147467259  # No ValuePattern
            if ptr == FAKE_TEXT_PAT and slot == 7:  # DocumentRange
                args[0]._obj.value = FAKE_RANGE
                return 0
            if ptr == FAKE_RANGE and slot == 12:  # GetText(maxLength, &bstr)
                args[1]._obj.value = FAKE_BSTR
                return 0
            return -2147467259

        def fake_release(p):
            val = p.value if isinstance(p, ctypes.c_void_p) else int(p or 0)
            if val:
                released.append(val)

        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = FAKE_UIA
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_vtbl_call", side_effect=fake_vtbl_call), \
                 patch.object(DH, "_bstr_to_str", return_value="line1\r\nline2"), \
                 patch.object(DH, "_com_release", side_effect=fake_release), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res = self.engine.act_input(
                    hwnd=7001,
                    steps=[{"action": "verify_input_text", "expected": "line1\nline2"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("inputVerified"))
            self.assertEqual(res.get("readbackMethod"), "uia_text")
            self.assertEqual(res.get("completedStepIndex"), 1)
            self.assertFalse(env.ctrl_a_sent())
            self.assertFalse(env.ctrl_c_sent())
            self.assertEqual(env.open_clipboard_calls, 0)
            self.assertIn(FAKE_RANGE, released)
            self.assertIn(FAKE_TEXT_PAT, released)
            self.assertIn(FAKE_EL, released)
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_08_verify_input_text_uses_wm_gettext_on_standard_edit_without_ctrl_c(self):
        """Standard Win32 Edit/RichEdit control uses WM_GETTEXT readback when UIA is unavailable, without touching clipboard."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "Notepad"
        env.window_classes[7002] = "Edit"
        env.window_pids[7001] = (22, 6060)
        env.children.add((7001, 7002))
        env.thread_focus[22] = 7002
        env.edit_texts[7002] = "hello from wm_gettext"

        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = 0
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res = self.engine.act_input(
                    hwnd=7001,
                    steps=[{"action": "verify_input_text", "expected": "hello from wm_gettext"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("inputVerified"))
            self.assertEqual(res.get("readbackMethod"), "wm_gettext")
            self.assertEqual(res.get("completedStepIndex"), 1)
            self.assertFalse(env.ctrl_a_sent())
            self.assertFalse(env.ctrl_c_sent())
            self.assertEqual(env.open_clipboard_calls, 0)

            # RichEdit trailing CR with TM_RICHTEXT is stripped cleanly
            env.window_classes[7002] = "RichEdit50W"
            env.edit_texts[7002] = "rich text draft\r"
            env.richedit_modes[7002] = WC.TM_RICHTEXT
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res_re = self.engine.act_input(
                    hwnd=7001,
                    steps=[{"action": "verify_input_text", "expected": "rich text draft"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res_re["ok"], res_re)
            self.assertEqual(res_re.get("readbackMethod"), "wm_gettext")

            # ES_PASSWORD Edit control must be skipped by read_edit_control_text
            env.window_classes[7002] = "Edit"
            env.window_styles[7002] = WC.ES_PASSWORD
            self.assertIsNone(WC.read_edit_control_text(7001, user32=env.user32))
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_09_terminal_windows_never_receive_ctrl_c_during_verify_readback(self):
        """All terminal/console window classes (direct, case-insensitive, child->root, focused child) NEVER receive Ctrl+C or Ctrl+A."""
        terminal_classes = [
            "ConsoleWindowClass",
            "consolewindowclass",
            "CASCADIA_HOSTING_WINDOW_CLASS",
            "cascadia_hosting_window_class",
            "WindowsTerminal",
            "mintty",
            "MinTTY",
            "PuTTY",
            "VirtualConsoleClass",
            "Alacritty",
            "org.wezfurlong.wezterm",
            "WezTerm",
            "Hyper",
            "ConEmu",
            "kitty",
        ]
        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = 0  # UIA unavailable -> must NOT fall back to Ctrl+C!
        try:
            for cls_name in terminal_classes:
                with self.subTest(terminal_class=cls_name):
                    env = _FakeWin32ClipboardEnv()
                    env.window_classes[7001] = cls_name
                    env.seed_formats([(WC.CF_UNICODETEXT, "untouched".encode("utf-16-le") + b"\x00\x00")])

                    with patch.object(DH, "_user32", env.user32), \
                         patch.object(DH, "_kernel32", env.kernel32), \
                         patch.object(DH, "_is_process_elevated", return_value=False), \
                         patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                        res = self.engine.act_input(
                            hwnd=7001,
                            steps=[
                                {"action": "verify_input_text", "expected": "echo hello"},
                                {"action": "keypress", "key": "enter"},
                            ],
                            check_active_user_input=False,
                            enable_physical_brake=False,
                        )
                    self.assertFalse(res["ok"])
                    self.assertEqual(res.get("status"), "clipboard_readback_skipped_terminal")
                    self.assertEqual(res.get("errorCode"), "clipboard_readback_skipped_terminal")
                    self.assertFalse(res.get("inputVerified"))
                    self.assertTrue(res.get("verificationSkipped"))
                    self.assertTrue(res.get("clipboardReadbackSkipped"))
                    self.assertEqual(res.get("readbackMethod"), "skipped_terminal")
                    self.assertEqual(res.get("verificationReason"), "terminal_clipboard_readback_skipped")
                    self.assertEqual(res.get("terminalWindowClass"), cls_name)
                    self.assertFalse(env.ctrl_c_sent(), f"Ctrl+C was sent to terminal {cls_name}!")
                    self.assertFalse(env.ctrl_a_sent(), f"Ctrl+A was sent to terminal {cls_name}!")
                    self.assertFalse(env.enter_sent())
                    self.assertEqual(env.open_clipboard_calls, 0)

            # Child HWND hosted inside Windows Terminal top-level CASCADIA_HOSTING_WINDOW_CLASS
            env_child = _FakeWin32ClipboardEnv()
            env_child.fg_hwnd = 7100
            env_child.window_classes[7100] = "Windows.UI.Input.InputSite.WindowClass"
            env_child.window_classes[7000] = "CASCADIA_HOSTING_WINDOW_CLASS"
            env_child.ancestors[7100] = 7000
            with patch.object(DH, "_user32", env_child.user32), \
                 patch.object(DH, "_kernel32", env_child.kernel32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res_child = self.engine.act_input(
                    hwnd=7100,
                    steps=[{"action": "verify_input_text", "expected": "ls"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertEqual(res_child.get("status"), "clipboard_readback_skipped_terminal")
            self.assertEqual(res_child.get("terminalWindowClass"), "CASCADIA_HOSTING_WINDOW_CLASS")
            self.assertFalse(env_child.ctrl_c_sent())

            # Parent wrapper window whose focused child is ConEmu's VirtualConsoleClass
            env_parent = _FakeWin32ClipboardEnv()
            env_parent.fg_hwnd = 7200
            env_parent.window_classes[7200] = "CustomHostWrapper"
            env_parent.window_classes[7201] = "VirtualConsoleClass"
            env_parent.window_pids[7200] = (33, 8080)
            env_parent.children.add((7200, 7201))
            env_parent.thread_focus[33] = 7201
            with patch.object(DH, "_user32", env_parent.user32), \
                 patch.object(DH, "_kernel32", env_parent.kernel32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res_parent = self.engine.act_input(
                    hwnd=7200,
                    steps=[{"action": "verify_input_text", "expected": "pwd"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertEqual(res_parent.get("status"), "clipboard_readback_skipped_terminal")
            self.assertEqual(res_parent.get("terminalWindowClass"), "VirtualConsoleClass")
            self.assertFalse(env_parent.ctrl_c_sent())
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_10_terminal_with_uia_text_pattern_verifies_without_ctrl_c(self):
        """Windows Terminal exposing UIA TextPattern buffer verifies trailing command via UIA without ever sending Ctrl+C."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "CASCADIA_HOSTING_WINDOW_CLASS"
        env.window_pids[7001] = (44, 9090)

        FAKE_UIA = 0x1010
        FAKE_EL = 0x2010
        FAKE_TPAT = 0x3010
        FAKE_RNG = 0x3510
        FAKE_BSTR = 0x4010

        def fake_vtbl_call(ptr, slot, _restype, _argtypes, *args):
            if ptr == FAKE_UIA and slot == 8:
                args[0]._obj.value = FAKE_EL
                return 0
            if ptr == FAKE_EL and slot == 20:
                args[0]._obj.value = 9090
                return 0
            if ptr == FAKE_EL and slot == 36:
                args[0]._obj.value = 7001
                return 0
            if ptr == FAKE_EL and slot == 14 and args[0] == WC.UIA_TEXT_PATTERN_ID:
                args[2]._obj.value = FAKE_TPAT
                return 0
            if ptr == FAKE_TPAT and slot == 7:
                args[0]._obj.value = FAKE_RNG
                return 0
            if ptr == FAKE_RNG and slot == 12:
                args[1]._obj.value = FAKE_BSTR
                return 0
            return -2147467259

        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = FAKE_UIA
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_vtbl_call", side_effect=fake_vtbl_call), \
                 patch.object(DH, "_bstr_to_str", return_value="PS C:\\work> echo hello_world   \r\n"), \
                 patch.object(DH, "_com_release", lambda _p: None), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res = self.engine.act_input(
                    hwnd=7001,
                    steps=[{"action": "verify_input_text", "expected": "echo hello_world"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("inputVerified"))
            self.assertEqual(res.get("readbackMethod"), "uia_text")
            self.assertFalse(env.ctrl_c_sent())
            self.assertEqual(env.open_clipboard_calls, 0)
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_11_non_terminal_clipboard_fallback_preserves_multiformat_and_sets_privacy_markers(self):
        """When UIA/WM_GETTEXT are unavailable on a non-terminal app, clipboard readback preserves multi-format data and sets privacy markers on sentinel."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "CustomCanvasChatWnd"
        rtf_fmt = env.register_format("Rich Text Format")
        orig_dib = b"PNG_OR_DIB_IMAGE_BYTES"
        orig_rtf = br"{\rtf1\ansi Original}"
        env.seed_formats([
            (WC.CF_DIB, orig_dib),
            (rtf_fmt, orig_rtf),
        ])

        sentinel_formats_seen: dict[int, bytes] = {}

        def _on_ctrl_c(e: _FakeWin32ClipboardEnv):
            # Capture clipboard state right before Ctrl+C overwrites sentinel
            sentinel_formats_seen.update(e.snapshot_bytes())
            # Simulate target app copying the box contents to clipboard
            e.set_external_text("draft message text")

        env.on_ctrl_c = _on_ctrl_c

        orig_uia_ptr = self.engine._uia_ptr
        self.engine._uia_ptr = 0
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_is_process_elevated", return_value=False), \
                 patch.object(DH, "_window_rect", return_value=[0, 0, 800, 600]):
                res = self.engine.act_input(
                    hwnd=7001,
                    steps=[{"action": "verify_input_text", "expected": "draft message text"}],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res.get("inputVerified"))
            self.assertEqual(res.get("readbackMethod"), "clipboard")
            self.assertTrue(env.ctrl_a_sent())
            self.assertTrue(env.ctrl_c_sent())

            # Privacy markers were set when writing the sentinel
            for marker_name in (
                WC.CLIPBOARD_PRIVACY_FORMAT_EXCLUDE_MONITOR,
                WC.CLIPBOARD_PRIVACY_FORMAT_HISTORY,
                WC.CLIPBOARD_PRIVACY_FORMAT_CLOUD,
            ):
                fid = env.registered_names.get(marker_name)
                self.assertIn(fid, sentinel_formats_seen)

            # Original CF_DIB and RTF were restored byte-for-byte after verification
            restored = env.snapshot_bytes()
            self.assertEqual(restored.get(WC.CF_DIB), orig_dib)
            self.assertEqual(restored.get(rtf_fmt), orig_rtf)
            self.assertNotIn(WC.CF_UNICODETEXT, restored)
        finally:
            self.engine._uia_ptr = orig_uia_ptr

    def test_12_non_destructive_readback_rejects_unversioned_or_hwnd_mismatched_snapshot_el(self):
        """element_id snapshot lookup requires non-empty snapshot_version AND matching hwnd (never falls back to latest snapshot)."""
        env = _FakeWin32ClipboardEnv()
        env.window_classes[7001] = "Notepad"
        env.window_pids[7001] = (55, 7777)

        FAKE_UIA = 0x1020
        FAKE_ROOT = 0x1520
        FAKE_SNAP_EL = 0x2020
        FAKE_FOCUSED_EL = 0x2021
        FAKE_SNAP_PAT = 0x3020
        FAKE_FOCUSED_PAT = 0x3021
        FAKE_BSTR_SNAP = 0x4020
        FAKE_BSTR_FOCUSED = 0x4021

        find_ref_calls: list[dict] = []

        def fake_find_ref(_root, **kw):
            find_ref_calls.append(kw)
            return FAKE_SNAP_EL

        def fake_vtbl_call(ptr, slot, _restype, _argtypes, *args):
            if ptr == FAKE_UIA and slot == 6:  # ElementFromHandle
                args[1]._obj.value = FAKE_ROOT
                return 0
            if ptr == FAKE_UIA and slot == 8:  # GetFocusedElement
                args[0]._obj.value = FAKE_FOCUSED_EL
                return 0
            if ptr == FAKE_FOCUSED_EL and slot == 20:
                args[0]._obj.value = 7777
                return 0
            if ptr == FAKE_FOCUSED_EL and slot == 36:
                args[0]._obj.value = 7001
                return 0
            if ptr == FAKE_SNAP_EL and slot == 14 and args[0] == WC.UIA_VALUE_PATTERN_ID:
                args[2]._obj.value = FAKE_SNAP_PAT
                return 0
            if ptr == FAKE_FOCUSED_EL and slot == 14 and args[0] == WC.UIA_VALUE_PATTERN_ID:
                args[2]._obj.value = FAKE_FOCUSED_PAT
                return 0
            if ptr == FAKE_SNAP_PAT and slot == 4:
                args[0]._obj.value = FAKE_BSTR_SNAP
                return 0
            if ptr == FAKE_FOCUSED_PAT and slot == 4:
                args[0]._obj.value = FAKE_BSTR_FOCUSED
                return 0
            return -2147467259

        def fake_bstr(bstr_ptr):
            if bstr_ptr == FAKE_BSTR_SNAP:
                return "from-matched-snapshot"
            if bstr_ptr == FAKE_BSTR_FOCUSED:
                return "from-focused-element"
            return ""

        orig_uia_ptr = self.engine._uia_ptr
        orig_snaps = dict(self.engine._snapshots)
        self.engine._uia_ptr = FAKE_UIA
        self.engine._snapshots = {
            "sv_boot_7001_1": {
                "hwnd": 7001,
                "controls": {"el_1": {"runtimeId": [1, 2], "aid": "box", "name": "Input", "role": "Edit"}},
            },
            "sv_boot_9999_2": {
                "hwnd": 9999,
                "controls": {"el_1": {"runtimeId": [9, 9], "aid": "other", "name": "Other", "role": "Edit"}},
            },
        }
        try:
            with patch.object(DH, "_user32", env.user32), \
                 patch.object(DH, "_kernel32", env.kernel32), \
                 patch.object(DH, "_vtbl_call", side_effect=fake_vtbl_call), \
                 patch.object(DH, "_bstr_to_str", side_effect=fake_bstr), \
                 patch.object(DH, "_com_release", lambda _p: None), \
                 patch.object(self.engine, "_find_element_by_ref", side_effect=fake_find_ref):
                # 1. Empty snapshot_version must NOT fall back to latest snapshot; falls through to GetFocusedElement
                txt1, m1 = self.engine._read_input_text_non_destructive(
                    7001, "from-focused-element", element_id="el_1", snapshot_version="",
                )
                self.assertEqual((txt1, m1), ("from-focused-element", "uia_value"))
                self.assertEqual(find_ref_calls, [])

                # 2. Snapshot whose hwnd != eff_hwnd must NOT be used; falls through to GetFocusedElement
                txt2, m2 = self.engine._read_input_text_non_destructive(
                    7001, "from-focused-element", element_id="el_1", snapshot_version="sv_boot_9999_2",
                )
                self.assertEqual((txt2, m2), ("from-focused-element", "uia_value"))
                self.assertEqual(find_ref_calls, [])

                # 3. Non-empty snapshot_version with matching hwnd resolves snapshot element cleanly
                txt3, m3 = self.engine._read_input_text_non_destructive(
                    7001, "from-matched-snapshot", element_id="el_1", snapshot_version="sv_boot_7001_1",
                )
                self.assertEqual((txt3, m3), ("from-matched-snapshot", "uia_value"))
                self.assertEqual(len(find_ref_calls), 1)
                self.assertEqual(find_ref_calls[0]["runtime_id"], [1, 2])
        finally:
            self.engine._uia_ptr = orig_uia_ptr
            self.engine._snapshots = orig_snaps


if __name__ == "__main__":
    unittest.main()
