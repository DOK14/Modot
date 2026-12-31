"""Tests for M4.1 + M4.2 macOS native Swift desktop backend, concurrency, permissions, and routes."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_tools as DT


MOCK_HELPER_CODE = textwrap.dedent(r"""
import json
import os
import sys
import threading
import time

state = {
    "accessibility": True,
    "screenRecording": True,
    "isAdhoc": False,
    "appPath": "/Users/test/Applications/Modot.app",
    "targets": [
        {
            "targetId": "mac:101:202",
            "backend": "mac_host_desktop",
            "isolatedInput": False,
            "pid": 101,
            "windowNumber": 202,
            "appName": "Calculator",
            "bundleId": "com.apple.calculator",
            "title": "Calculator",
            "state": "visible_background",
            "bounds": [100, 120, 320, 480],
            "processExe": "/System/Applications/Calculator.app/Contents/MacOS/Calculator",
        }
    ],
}

write_lock = threading.Lock()


def send(req_id, result):
    line = json.dumps({"id": req_id, "result": result}, ensure_ascii=False) + "\n"
    with write_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def perms():
    return {
        "accessibility": state["accessibility"],
        "screenRecording": state["screenRecording"],
        "isAdhoc": state.get("isAdhoc", False),
        "appPath": state.get("appPath", "/Users/test/Applications/Modot.app"),
        "signingMode": "adhoc" if state.get("isAdhoc") else "certificate",
        "accessibilitySettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
        "screenRecordingSettingsUrl": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    }


def handle(req_id, method, params):
    if method == "ping":
        send(req_id, {"ok": True, "platform": "darwin", "permissions": perms()})
        return
    if method == "set_mock_state":
        for k, v in params.items():
            state[k] = v
        send(req_id, {"ok": True})
        return
    if method == "permissions":
        send(req_id, {"ok": True, "permissions": perms()})
        return
    if method == "request_permission":
        kind = str(params.get("kind") or "accessibility").lower()
        open_settings = bool(params.get("open_settings"))
        res = {
            "ok": True,
            "kind": kind,
            "promptedAccessibility": kind in {"accessibility", "all", "both"},
            "promptedScreenRecording": kind in {"screen_recording", "screenrecording", "all", "both"},
            "permissions": perms(),
        }
        if open_settings:
            res["openedUrl"] = (
                "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
                if kind in {"screen_recording", "screenrecording"}
                else "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
            )
        send(req_id, res)
        return
    if method == "open_permission_settings":
        kind = params.get("kind") or "accessibility"
        url = (
            "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"
            if kind in {"screen_recording", "screenRecording"}
            else "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
        )
        send(req_id, {"ok": True, "opened": True, "url": url, "permissions": perms()})
        return
    if method == "list_targets":
        send(req_id, {"ok": True, "targets": state["targets"], "permissions": perms()})
        return
    if method == "capture_frame":
        send(req_id, {
            "ok": True,
            "mime": "image/jpeg",
            "width": 320,
            "height": 480,
            "dataUrl": "data:image/jpeg;base64,/9j/4AAQSkZJRg==",
            "title": "Calculator",
            "windowState": "visible_background",
            "windowBounds": [100, 120, 320, 480],
        })
        return
    if method == "observe_window":
        if params.get("element_id") == "__slow_timeout__":
            time.sleep(1.0)
        send(req_id, {
            "ok": True,
            "targetId": f"mac:{params['pid']}:{params['windowNumber']}",
            "executionBackend": "mac_host_desktop",
            "isolatedInput": False,
            "snapshotVersion": "mac_0001",
            "title": "Calculator",
            "app": "Calculator",
            "appName": "Calculator",
            "windowState": "visible_background",
            "bounds": [100, 120, 320, 480],
            "windowBounds": {"x": 100, "y": 120, "w": 320, "h": 480},
            "viewport": {"width": 320, "height": 480, "w": 320, "h": 480},
            "controlCount": 2,
            "controls": [
                {"elementId": "mac_el_0", "role": "Button", "name": "2", "patterns": ["Invoke"], "bounds": [10, 200, 50, 50]},
                {"elementId": "mac_el_1", "role": "PasswordEdit", "name": "Password", "isPassword": True, "patterns": ["Value"], "bounds": [10, 260, 180, 32]},
            ],
            "ocrLines": [{"text": "Calculator", "bounds": [10, 10, 120, 24], "center": [70, 22], "confidence": 0.99}],
            "ocrLineCount": 1,
            "ocrText": "Calculator",
            "ocrEngine": "apple_vision",
            "permissions": perms(),
        })
        return
    if method == "act_ax":
        t0 = time.monotonic()
        act = params.get("action") or ""
        if act == "slow_sleep":
            time.sleep(float(params.get("value") or 0.25))
        if params.get("element_id") == "mac_el_1" and act == "set_value":
            send(req_id, {
                "ok": False,
                "errorCode": "secure_input_protected",
                "inputOccupied": False,
                "focusStolenByApp": False,
                "error": "AXSecureTextField protected",
            })
            return
        t1 = time.monotonic()
        send(req_id, {
            "ok": True,
            "status": "control_acted",
            "action": act,
            "deliveryMode": "ax_background",
            "inputOccupied": False,
            "focusStolenByApp": False,
            "verifiedValue": params.get("value") if act == "set_value" else None,
            "valueMatched": True if act == "set_value" else None,
            "startedAt": t0,
            "finishedAt": t1,
            "pid": params.get("pid"),
            "windowNumber": params.get("windowNumber"),
            "title": "Calculator",
            "elementBounds": [110, 320, 50, 50],
            "pointerXY": [135, 345],
            "windowBounds": {"x": 100, "y": 120, "w": 320, "h": 480},
        })
        return
    if method == "act_input":
        fg = bool(params.get("force_foreground"))
        send(req_id, {
            "ok": True,
            "status": "completed_by_foreground_input" if fg else "completed_by_background_pid",
            "deliveryMode": "cooperative_foreground" if fg else "background_pid",
            "inputOccupied": fg,
            "focusStolenByApp": fg,
            "completedStepIndex": len(params.get("steps") or []),
            "totalSteps": len(params.get("steps") or []),
            "stepsEcho": params.get("steps"),
            "title": "Calculator",
            "windowBounds": {"x": 100, "y": 120, "w": 320, "h": 480},
        })
        return
    if method == "act_click_text":
        auto_fg = bool(params.get("auto_foreground"))
        send(req_id, {
            "ok": True,
            "status": "clicked_and_typed_live_text" if params.get("type_text") else "clicked_live_text",
            "deliveryMode": "cooperative_foreground" if auto_fg else "ax_background",
            "locator": "vision_ocr" if auto_fg else "vision_ocr_ax_hit",
            "autoForegroundEcho": auto_fg,
            "liveVerified": True,
            "screenChanged": True,
            "inputOccupied": auto_fg,
            "focusStolenByApp": auto_fg,
            "broughtToForeground": auto_fg,
            "focusRestored": auto_fg,
            "cursorRestored": auto_fg,
            "matchedText": params.get("text"),
            "typedText": params.get("type_text"),
            "selectedAll": bool(params.get("select_all")),
            "pressedEnter": bool(params.get("press_enter")),
            "title": "Notes",
            "windowBounds": {"x": 100, "y": 120, "w": 600, "h": 500},
        })
        return
    if method == "act_scroll_read":
        send(req_id, {
            "ok": True,
            "status": "scroll_read_completed",
            "deliveryMode": "background_pid",
            "direction": params.get("direction"),
            "pagesRead": int(params.get("pages") or 3),
            "reachedBoundary": True,
            "ocrLineCount": 2,
            "ocrLines": [{"text": "Line 1"}, {"text": "Line 2"}],
            "ocrText": "Line 1\nLine 2",
            "ocrEngine": "apple_vision",
            "inputOccupied": False,
            "focusStolenByApp": False,
            "title": "Notes",
            "windowBounds": {"x": 100, "y": 120, "w": 600, "h": 500},
        })
        return
    if method == "focus":
        send(req_id, {"ok": True, "raised": bool(params.get("raise")), "focusStolenByApp": bool(params.get("raise"))})
        return
    send(req_id, {"ok": False, "errorCode": "unsupported_method", "error": method})


for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    req = json.loads(line)
    req_id = req.get("id", "")
    method = req.get("method", "")
    params = req.get("params") or {}
    if method == "shutdown":
        send(req_id, {"ok": True})
        break
    threading.Thread(target=handle, args=(req_id, method, params), daemon=True).start()
""")


class _CrossPlatformMockSession(DB._MacHelperSession):
    """Spawns the mock Python helper script via real OS pipes on both POSIX and Windows."""

    def __init__(self, script_path: Path):
        super().__init__()
        self._script_path = script_path

    def _ensure_started(self):
        if os.name == "posix":
            return super()._ensure_started()
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return self._proc, None
            proc = subprocess.Popen(
                [sys.executable, "-u", str(self._script_path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            self._proc = proc
            reader = threading.Thread(target=self._read_loop, args=(proc,), daemon=True)
            reader.start()
            self._reader = reader
            return proc, None


class MacHostDesktopBackendTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._script = Path(self._tmp.name) / "mock_mac_desktop.py"
        shebang = f"#!{sys.executable}\n" if os.name == "posix" else ""
        self._script.write_text(shebang + MOCK_HELPER_CODE, encoding="utf-8")
        if os.name == "posix":
            self._script.chmod(self._script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        self._prev_env = os.environ.get("MODOT_MAC_DESKTOP_BIN")
        os.environ["MODOT_MAC_DESKTOP_BIN"] = str(self._script)
        self.session = _CrossPlatformMockSession(self._script)
        self.backend = DB.MacHostDesktopBackend(helper=self.session)

    def tearDown(self):
        self.backend.close()
        if self._prev_env is None:
            os.environ.pop("MODOT_MAC_DESKTOP_BIN", None)
        else:
            os.environ["MODOT_MAC_DESKTOP_BIN"] = self._prev_env
        self._tmp.cleanup()

    def test_target_ownership_and_parsing(self):
        self.assertTrue(self.backend.owns_target("mac:123:456"))
        self.assertFalse(self.backend.owns_target("win:1a2b"))
        self.assertFalse(self.backend.owns_target("tab:1"))
        self.assertEqual(self.backend.parse_target("mac:123:456"), (123, 456))
        for bad in ("", "win:123", "mac:123", "mac:0:1", "mac:1:0", "mac:-1:2", "mac:abc:def"):
            with self.assertRaises(ValueError):
                self.backend.parse_target(bad)
        self.assertIs(DB.resolve_backend("mac:101:202"), DB.mac_host_backend())

    def test_permission_status_matrix_and_deeplink(self):
        with mock.patch.object(DB.sys, "platform", "darwin"):
            self.assertTrue(self.backend.available())
            for ax, sc, expected in (
                (False, False, "permissions_missing"),
                (False, True, "accessibility_missing"),
                (True, False, "screen_recording_missing"),
                (True, True, "ready"),
            ):
                self.session.call("set_mock_state", {"accessibility": ax, "screenRecording": sc, "isAdhoc": False})
                items, st = self.backend.list_targets_with_status()
                self.assertEqual(len(items), 1)
                self.assertEqual(st["status"], expected)
                self.assertEqual(st["permissions"]["accessibility"], ax)
                self.assertEqual(st["permissions"]["screenRecording"], sc)
                self.assertEqual(st["capabilities"]["canObserveControls"], ax)
                self.assertEqual(st["capabilities"]["canBackgroundControl"], ax)
                self.assertEqual(st["capabilities"]["canCaptureAndOcr"], sc)
                self.assertEqual(st["capabilities"]["canLiveMonitor"], sc)

            # Ad-hoc signature surfaces explicit remove-and-readd guidance when permission is missing
            self.session.call("set_mock_state", {"accessibility": False, "screenRecording": True, "isAdhoc": True})
            _, st_adhoc = self.backend.list_targets_with_status()
            self.assertIn("ad-hoc", st_adhoc["error"])
            self.assertIn("Modot.app", st_adhoc["error"])
            self.session.call("set_mock_state", {"accessibility": True, "screenRecording": True, "isAdhoc": False})

            p = self.backend.permissions()
            self.assertTrue(p["ok"])
            self.assertIn("accessibilitySettingsUrl", p["permissions"])
            self.assertTrue(p["capabilities"]["canBackgroundControl"])

            req_ax = self.backend.request_permission("accessibility", open_settings=True)
            self.assertTrue(req_ax["ok"])
            self.assertTrue(req_ax["promptedAccessibility"])
            self.assertIn("Privacy_Accessibility", req_ax["openedUrl"])

            opened_ax = self.backend.open_permission_settings("accessibility")
            self.assertTrue(opened_ax["opened"])
            self.assertIn("Privacy_Accessibility", opened_ax["url"])

            opened_sc = self.backend.open_permission_settings("screen_recording")
            self.assertTrue(opened_sc["opened"])
            self.assertIn("Privacy_ScreenCapture", opened_sc["url"])

    def test_observe_and_capture_monitor_frame(self):
        with mock.patch.object(DB.sys, "platform", "darwin"):
            obs = self.backend.observe("mac:101:202", capture="window", ocr="always")
            self.assertTrue(obs["ok"])
            self.assertEqual(obs["snapshotVersion"], "mac_0001")
            self.assertEqual(obs["executionBackend"], "mac_host_desktop")
            self.assertEqual(obs["ocrEngine"], "apple_vision")
            self.assertEqual(obs["controlCount"], 2)

            frame = self.backend.capture_monitor_frame("mac:101:202", max_width=784)
            self.assertTrue(frame["ok"])
            self.assertEqual(frame["mime"], "image/jpeg")
            self.assertTrue(frame["dataUrl"].startswith("data:image/jpeg;base64,"))

    def test_m42_action_routing_and_secure_field_guard(self):
        with mock.patch.object(DB.sys, "platform", "darwin"):
            # Tier 1 AX invoke
            r_ax = self.backend.act("mac:101:202", action="invoke", snapshot_version="mac_0001", element_id="mac_el_0")
            self.assertTrue(r_ax["ok"])
            self.assertEqual(r_ax["deliveryMode"], "ax_background")
            self.assertFalse(r_ax["focusStolenByApp"])

            # Tier 1 AX set_value on AXSecureTextField refused
            r_sec = self.backend.act(
                "mac:101:202", action="set_value", snapshot_version="mac_0001", element_id="mac_el_1", value="secret"
            )
            self.assertFalse(r_sec["ok"])
            self.assertEqual(r_sec["errorCode"], "secure_input_protected")

            # Tier 2 background CGEventPostToPid input_steps
            steps = [{"action": "click_at", "x": 50, "y": 60}, {"action": "type_text", "text": "hello"}]
            r_inp = self.backend.act("mac:101:202", action="click_at", input_steps=steps)
            self.assertTrue(r_inp["ok"])
            self.assertEqual(r_inp["deliveryMode"], "background_pid")
            self.assertFalse(r_inp["focusStolenByApp"])
            self.assertEqual(r_inp["completedStepIndex"], 2)

            # Visual OCR click_text (including region_bounds) MUST default to auto_foreground=False (never steal focus)
            r_ocr_bg = self.backend.act(
                "mac:101:202",
                action="click_text",
                text="7",
                region_bounds=[0, 120, 230, 288],
                cooperative=True,
            )
            self.assertTrue(r_ocr_bg["ok"])
            self.assertFalse(r_ocr_bg["autoForegroundEcho"])
            self.assertEqual(r_ocr_bg["deliveryMode"], "ax_background")
            self.assertEqual(r_ocr_bg["locator"], "vision_ocr_ax_hit")
            self.assertFalse(r_ocr_bg["focusStolenByApp"])
            self.assertFalse(r_ocr_bg["broughtToForeground"])

            # Explicit opt-in auto_foreground=True still forwards cooperative foreground fallback when requested
            r_txt = self.backend.act(
                "mac:101:202",
                action="click_text",
                text="Search",
                select_all=True,
                type_text="Modot",
                press_enter=True,
                auto_foreground=True,
            )
            self.assertTrue(r_txt["ok"])
            self.assertTrue(r_txt["autoForegroundEcho"])
            self.assertTrue(r_txt["focusStolenByApp"])
            self.assertTrue(r_txt["focusRestored"])
            self.assertTrue(r_txt["cursorRestored"])
            self.assertTrue(r_txt["selectedAll"])
            self.assertTrue(r_txt["pressedEnter"])

            # Scroll read
            r_sr = self.backend.act("mac:101:202", action="scroll_read", direction="up", pages=4)
            self.assertTrue(r_sr["ok"])
            self.assertEqual(r_sr["direction"], "up")
            self.assertEqual(r_sr["pagesRead"], 4)
            self.assertFalse(r_sr["focusStolenByApp"])

            # Explicit raise vs non-intrusive focus
            self.assertEqual(self.backend.focus("mac:101:202", {"clear": True}), {"ok": True, "skipped": True})
            r_focus = self.backend.focus("mac:101:202", {"raise": True})
            self.assertTrue(r_focus["ok"])
            self.assertTrue(r_focus["raised"])

    def test_cross_app_parallel_and_same_app_serial(self):
        with mock.patch.object(DB.sys, "platform", "darwin"):
            # Warm up helper process first
            self.assertTrue(self.backend.permissions()["ok"])

            # 1. Cross-app (different PIDs 201 vs 202) should overlap in time
            results_diff: list[dict] = []
            t0 = time.monotonic()

            def run_call(tid, out):
                out.append(self.backend.act(tid, action="slow_sleep", value="0.28"))

            th1 = threading.Thread(target=run_call, args=("mac:201:1", results_diff))
            th2 = threading.Thread(target=run_call, args=("mac:202:2", results_diff))
            th1.start()
            th2.start()
            # Also verify capture_monitor_frame runs concurrently without blocking behind PID 201 lock!
            time.sleep(0.05)
            f0 = time.monotonic()
            frame = self.backend.capture_monitor_frame("mac:201:1")
            f_elapsed = time.monotonic() - f0
            self.assertTrue(frame["ok"])
            self.assertLess(f_elapsed, 0.20, "monitor frame must not stall behind slow action")
            th1.join()
            th2.join()
            diff_elapsed = time.monotonic() - t0
            self.assertEqual(len(results_diff), 2)
            self.assertTrue(all(r.get("ok") for r in results_diff))
            self.assertLess(diff_elapsed, 0.50, f"cross-app calls should run in parallel, took {diff_elapsed:.3f}s")

            # 2. Same-app (same PID 301, two windows) MUST serialize via _pid_lock
            results_same: list[dict] = []
            s0 = time.monotonic()
            th3 = threading.Thread(target=run_call, args=("mac:301:1", results_same))
            th4 = threading.Thread(target=run_call, args=("mac:301:2", results_same))
            th3.start()
            th4.start()
            th3.join()
            th4.join()
            same_elapsed = time.monotonic() - s0
            self.assertEqual(len(results_same), 2)
            self.assertGreaterEqual(same_elapsed, 0.50, f"same-PID calls must serialize, took {same_elapsed:.3f}s")
            ordered = sorted(results_same, key=lambda r: r["startedAt"])
            self.assertGreaterEqual(ordered[1]["startedAt"], ordered[0]["finishedAt"] - 0.02)

    def test_should_stop_cancels_inflight_call(self):
        with mock.patch.object(DB.sys, "platform", "darwin"):
            self.assertTrue(self.backend.permissions()["ok"])
            stop_flag = [False]

            def trigger_stop():
                time.sleep(0.12)
                stop_flag[0] = True

            threading.Thread(target=trigger_stop, daemon=True).start()
            t0 = time.monotonic()
            res = self.backend.act(
                "mac:401:1",
                action="slow_sleep",
                value="4.0",
                should_stop=lambda: stop_flag[0],
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(res["ok"])
            self.assertEqual(res["errorCode"], "stopped")
            self.assertLess(elapsed, 1.2)

    def test_desktop_tools_routes_and_privacy_trim(self):
        raw_targets = [
            {
                "targetId": "mac:101:1",
                "backend": "mac_host_desktop",
                "appName": "1Password",
                "title": "1Password Vault - Secret",
                "state": "visible_background",
                "pid": 101,
                "processExe": "/Applications/1Password.app/Contents/MacOS/1Password",
            },
            {
                "targetId": "mac:102:2",
                "backend": "mac_host_desktop",
                "appName": "Calculator",
                "title": "Calculator",
                "state": "visible",
                "pid": 102,
                "processExe": "/System/Applications/Calculator.app/Contents/MacOS/Calculator",
            },
        ]
        trimmed, did_trim = DT._trim_empty_query_targets(raw_targets, "")
        self.assertTrue(did_trim)
        self.assertEqual(trimmed[0]["title"], DT._REDACTED_SENSITIVE_TITLE)
        self.assertNotIn("pid", trimmed[0])
        self.assertNotIn("processExe", trimmed[0])
        self.assertEqual(trimmed[1]["title"], "Calculator")
        self.assertEqual(trimmed[1]["pid"], 102)

        with mock.patch.object(DB.sys, "platform", "darwin"), \
             mock.patch.object(DT.sys, "platform", "darwin"), \
             mock.patch.object(DB, "_MAC_HOST_DESKTOP", self.backend):
            code, payload = DT.route("GET", ["permissions"], {}, {})
            self.assertEqual(code, 200)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["permissions"]["accessibility"])

            code2, payload2 = DT.route(
                "POST", ["open-permission-settings"], {}, {"kind": "screen_recording"}
            )
            self.assertEqual(code2, 200)
            self.assertTrue(payload2["opened"])
            self.assertIn("Privacy_ScreenCapture", payload2["url"])

            code_req, payload_req = DT.route(
                "POST", ["request-permission"], {}, {"kind": "accessibility", "openSettings": True}
            )
            self.assertEqual(code_req, 200)
            self.assertTrue(payload_req["ok"])
            self.assertTrue(payload_req["promptedAccessibility"])
            self.assertIn("Privacy_Accessibility", payload_req["openedUrl"])

            # Exercise full live monitor-frame route with an active mac: focus state
            from loop import paths as P
            data_root = Path(self._tmp.name) / "data"
            sdir = data_root / "runs" / "conv-mac-1"
            DT._save_focus(
                sdir,
                {
                    "active": True,
                    "stage": "acting",
                    "targetId": "mac:101:202",
                    "title": "Calculator",
                },
            )
            with mock.patch.object(P, "data_root", return_value=data_root):
                DT._MONITOR_FRAME_CACHE.clear()
                DT._MONITOR_PREVIEW_SAVE_TS.clear()
                code3, payload3 = DT.route(
                    "GET", ["monitor-frame"], {"conversationId": ["conv-mac-1"], "live": ["1"]}, {}
                )
                self.assertEqual(code3, 200)
                self.assertTrue(payload3["ok"])
                self.assertTrue(payload3["live"])
                self.assertEqual(payload3["mime"], "image/jpeg")
                self.assertEqual(payload3["focus"]["overlayVisibility"], "occluded")
                # Live monitor-frame must persist fallback preview so hasPreview / previewVersion populate
                self.assertTrue(payload3["focus"].get("hasPreview"))
                self.assertTrue(bool(payload3["focus"].get("previewVersion")))
                stored_focus = DT._load_focus(sdir)
                self.assertTrue(stored_focus and stored_focus.get("hasPreview"))
                self.assertEqual(stored_focus.get("previewVersion"), payload3["focus"].get("previewVersion"))

                code_prev, payload_prev = DT.route(
                    "GET", ["preview"], {"conversationId": ["conv-mac-1"]}, {}
                )
                self.assertEqual(code_prev, 200)
                self.assertTrue(payload_prev["ok"])
                self.assertEqual(payload_prev["mime"], "image/jpeg")
                self.assertEqual(payload_prev["version"], payload3["focus"]["previewVersion"])

                code_fb, payload_fb = DT.route(
                    "GET", ["monitor-frame"], {"conversationId": ["conv-mac-1"], "live": ["0"]}, {}
                )
                self.assertEqual(code_fb, 200)
                self.assertTrue(payload_fb["ok"])
                self.assertFalse(payload_fb["live"])
                self.assertEqual(payload_fb["mime"], "image/jpeg")

                code4, payload4 = DT.route("GET", ["monitor-frame"], {}, {})
                self.assertEqual(code4, 404)

    def test_readable_chinese_action_labels_for_background_and_foreground(self):
        self.assertEqual(
            DT._format_desktop_action_label("invoke", target_label="5", delivery_mode="ax_background", focus_stolen=False),
            "后台点击「5」（不抢焦点）",
        )
        self.assertEqual(
            DT._format_desktop_action_label("invoke", delivery_mode="ax_background", focus_stolen=False),
            "后台点击（不抢焦点）",
        )
        self.assertEqual(
            DT._format_desktop_action_label("invoke", target_label="5", preparing=True),
            "准备点击「5」",
        )
        self.assertEqual(
            DT._format_desktop_action_label("click_text", target_label="5", delivery_mode="cooperative_foreground", focus_stolen=True),
            "前台点击文字「5」（完成后归还焦点）",
        )
        self.assertEqual(
            DT._format_desktop_action_label("invoke", highlight_label="自定义说明", delivery_mode="ax_background"),
            "自定义说明",
        )

    def test_vision_ocr_cold_start_timeout_and_retry_hint(self):
        seen_timeouts: list[float] = []
        orig_call = self.session.call

        def spy_call(method, params=None, *, timeout=15.0, should_stop=None):
            seen_timeouts.append(timeout)
            return orig_call(method, params, timeout=timeout, should_stop=should_stop)

        with mock.patch.object(DB.sys, "platform", "darwin"), \
             mock.patch.object(self.session, "call", side_effect=spy_call):
            # 1. ocr='none' stays fast (20s) even before Vision is warmed
            obs_no_ocr = self.backend.observe("mac:101:202", capture="none", ocr="none")
            self.assertTrue(obs_no_ocr["ok"])
            self.assertEqual(seen_timeouts[-1], 20.0)

            # Reset warmed state (mock observe returns ocrEngine='apple_vision' unconditionally)
            self.backend._ocr_warmed = False

            # 2. First OCR-capable observe uses 90s cold-start timeout
            obs_cold = self.backend.observe("mac:101:202", capture="window", ocr="always")
            self.assertTrue(obs_cold["ok"])
            self.assertEqual(seen_timeouts[-1], 90.0)
            self.assertTrue(self.backend._ocr_warmed)

            # 3. Subsequent OCR observe drops back to 20s once warmed
            obs_warm = self.backend.observe("mac:101:202", capture="window", ocr="always")
            self.assertTrue(obs_warm["ok"])
            self.assertEqual(seen_timeouts[-1], 20.0)

        # 4. Timeout on observe_window returns retryable Vision cold-start guidance
        with mock.patch.object(DB.sys, "platform", "darwin"):
            self.assertTrue(self.backend.permissions()["ok"])
            res_obs_to = self.backend.observe(
                "mac:101:202", capture="window", ocr="always", element_id="__slow_timeout__", timeout=0.08
            )
            self.assertFalse(res_obs_to["ok"])
            self.assertEqual(res_obs_to["errorCode"], "timeout")
            self.assertTrue(res_obs_to.get("retryable"))
            self.assertIn("Vision", res_obs_to["error"])

    def test_sck_timeout_auto_restarts_helper_and_retries_once(self):
        calls: list[str] = []
        killed: list[bool] = []
        orig_kill = self.session.kill

        def fake_call(method, params=None, *, timeout=15.0, should_stop=None):
            calls.append(method)
            if len(calls) == 1:
                return {
                    "ok": False,
                    "errorCode": "screen_capture_timeout",
                    "sckTimedOut": True,
                    "error": "无法抓取窗口画面：screen_capture_timeout(sc_screenshot_manager)",
                }
            return {
                "ok": True,
                "status": "clicked_live_text",
                "captureEngine": "screen_capture_kit",
                "locator": "vision_ocr",
                "ocrLineCount": 16,
                "matchedText": "5",
                "deliveryMode": "background_pid",
            }

        def spy_kill():
            killed.append(True)
            orig_kill()

        with mock.patch.object(DB.sys, "platform", "darwin"), \
             mock.patch.object(self.session, "call", side_effect=fake_call), \
             mock.patch.object(self.session, "kill", side_effect=spy_kill):
            res = self.backend.act("mac:101:202", action="click_text", text="5")
            self.assertTrue(res["ok"])
            self.assertEqual(res["captureEngine"], "screen_capture_kit")
            self.assertEqual(calls, ["act_click_text", "act_click_text"])
            self.assertEqual(len(killed), 1)

        # Observe with capture='window' also retries once on captureError=screen_capture_timeout(...)
        calls.clear()
        killed.clear()

        def fake_obs(method, params=None, *, timeout=15.0, should_stop=None):
            calls.append(method)
            if len(calls) == 1:
                return {
                    "ok": True,
                    "controlCount": 28,
                    "captureError": "screen_capture_timeout(sc_shareable_content)",
                    "sckTimedOut": True,
                }
            return {
                "ok": True,
                "controlCount": 28,
                "captureEngine": "screen_capture_kit",
                "ocrLineCount": 16,
                "ocrEngine": "apple_vision",
            }

        with mock.patch.object(DB.sys, "platform", "darwin"), \
             mock.patch.object(self.session, "call", side_effect=fake_obs), \
             mock.patch.object(self.session, "kill", side_effect=spy_kill):
            obs = self.backend.observe("mac:101:202", capture="window", ocr="always")
            self.assertTrue(obs["ok"])
            self.assertEqual(obs["captureEngine"], "screen_capture_kit")
            self.assertEqual(calls, ["observe_window", "observe_window"])
            self.assertEqual(len(killed), 1)

    def test_electron_in_process_bridge_priority_and_fallback(self):
        # 1. When Electron /mac-desktop/call bridge is available, MacHostDesktopBackend routes through it
        #    without spawning a subprocess helper (eliminating macOS TCC -3801 on detached CLIs).
        from http.server import BaseHTTPRequestHandler, HTTPServer
        received: list[dict] = []
        token = "test-mac-bridge-token"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_POST(self):
                if self.headers.get("X-Modot-Browser-Token") != token or self.path != "/mac-desktop/call":
                    self.send_response(403)
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                received.append(body)
                if body.get("method") == "permissions":
                    reply = {
                        "ok": True,
                        "permissions": {
                            "accessibility": True,
                            "screenRecording": True,
                            "hostMode": "in_process_dylib",
                            "hostPid": 4242,
                        },
                    }
                elif body.get("method") == "act_click_text":
                    reply = {
                        "ok": True,
                        "status": "clicked_live_text",
                        "locator": "ax_semantic",
                        "deliveryMode": "ax_background",
                        "focusStolenByApp": False,
                        "controlName": body.get("params", {}).get("text", ""),
                    }
                else:
                    reply = {"ok": False, "errorCode": "mac_native_addon_unavailable", "error": "fallback"}
                raw = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            data_root = Path(self._tmp.name) / "bridge-data"
            meta_file = data_root / "runs" / "workbench" / "browser-cdp-bridge.json"
            meta_file.parent.mkdir(parents=True, exist_ok=True)
            meta_file.write_text(json.dumps({"port": port, "token": token, "pid": 4242}), encoding="utf-8")

            backend = DB.MacHostDesktopBackend()
            with mock.patch.object(DB.sys, "platform", "darwin"), \
                 mock.patch.object(DB.W.P, "data_root", return_value=data_root), \
                 mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MODOT_MAC_DESKTOP_BIN", None)
                perms = backend.permissions()
                self.assertTrue(perms["ok"])
                self.assertEqual(perms["permissions"]["hostMode"], "in_process_dylib")
                self.assertEqual(perms["permissions"]["hostPid"], 4242)

                clicked = backend.act("mac:101:202", action="click_text", text="5")
                self.assertTrue(clicked["ok"])
                self.assertEqual(clicked["locator"], "ax_semantic")
                self.assertEqual(clicked["deliveryMode"], "ax_background")
                self.assertFalse(clicked["focusStolenByApp"])
                self.assertEqual([r["method"] for r in received], ["permissions", "act_click_text"])

                # 2. When Electron bridge reports mac_native_addon_unavailable, gracefully fall back to _helper.
                with mock.patch.object(backend._helper, "call", return_value={"ok": True, "targets": [], "permissions": {"accessibility": True, "screenRecording": True}}) as mock_cli:
                    items, st = backend.list_targets_with_status()
                    self.assertEqual(items, [])
                    self.assertEqual(st["status"], "empty")
                    mock_cli.assert_called_once()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_swift_source_and_packaging_invariants(self):
        import re
        swift_path = ROOT / "bin" / "modot-mac-desktop.swift"
        self.assertTrue(swift_path.is_file())
        src = swift_path.read_text(encoding="utf-8")
        for required in (
            "AXIsProcessTrusted",
            "AXIsProcessTrustedWithOptions",
            "CGPreflightScreenCaptureAccess",
            "CGRequestScreenCaptureAccess",
            "cachedSignMeta",
            "request_permission",
            "AXManualAccessibility",
            "SCShareableContent",
            "SCScreenshotManager",
            "WindowStreamManager",
            "WindowStreamOutput",
            "SCStreamOutput",
            "SCStreamDelegate",
            "sc_stream_live",
            "stop_stream",
            "#if MODOT_DYLIB",
            "modot_mac_desktop_init",
            "modot_mac_desktop_call_async",
            "modot_mac_desktop_shutdown",
            "in_process_dylib",
            "ax_semantic",
            "vision_ocr_ax_hit",
            "coordinate_ax_hit",
            "findAXElementAtPoint",
            "AXUIElementCopyElementAtPosition",
            "tagBackgroundMouseWindow",
            "background_click_rejected",
            "minCapturedAt",
            "sc_stream_no_new_frame",
            "thumbnailGray64",
            "handleConfigureNonActivatingPanel",
            "configure_nonactivating_panel",
            "ModotNonActivatingPanel",
            "NativeMonitorPanelManager",
            "monitor_panel_sync",
            "monitor_panel_sample",
            "monitor_panel_hide",
            "monitor_panel_status",
            "isReleasedWhenClosed = false",
            "acceptsFirstMouse",
            ".nonactivatingPanel",
            "hidesOnDeactivate",
            "becomesKeyOnlyIfNeeded",
            "requirePressable",
            "ScreenCaptureProbeCache",
            "captureWindowViaScreencaptureCLI",
            "captureWindowViaSelfSubprocess",
            "screen_capture_kit_isolated",
            "--capture-window",
            "/usr/sbin/screencapture",
            "captureGate",
            "analyzeImageStats",
            "flattenOpaqueRGB",
            "capture_blank_frame",
            "capture_busy",
            "preferIsolatedUntil",
            "sc_screenshot_manager",
            "sckTimedOut",
            "overlayVisibilityForState",
            "NSApplication.shared",
            "setActivationPolicy(.prohibited)",
            "app.run()",
            "VNRecognizeTextRequest",
            "minimumTextHeight",
            "boundingBox(for:",
            "warmVisionOCRAsync",
            "AXSecureTextField",
            "secure_input_protected",
            ".postToPid(",
            "kAXPressAction",
            "kAXValueAttribute",
            '"AXExpanded"',
            "controlName",
            "ax_text_fallback",
            "ocrError",
            "imageStats",
            "handleActAX",
            "handleActInput",
            "handleActClickText",
            "handleActScrollRead",
        ):
            self.assertIn(required, src, f"missing expected symbol/handler in Swift helper: {required}")
        # Never use non-existent SDK constant, private SPI, invalid Swift C-function call, untyped subscript `?? []`,
        # redundant double-unwrap on Swift 5 SE-0230 `try?`, or temporary CGColor on unowned(unsafe) backgroundColor
        self.assertNotIn("kAXDisclosedAttribute", src)
        self.assertNotIn("_AXUIElementGetWindow", src)
        self.assertNotIn("CGEventPostToPid(", src)
        self.assertIn("let subRect = try? cand.boundingBox(for:", src)
        self.assertNotIn("let subRect = subRectOpt", src)
        self.assertIn("cfg.backgroundColor = captureBgColor", src)
        self.assertNotIn("cfg.backgroundColor = CGColor(", src)
        self.assertIsNone(re.search(r'\]\s*\?\?\s*\[\]', src), "untyped `subscript ?? []` fails Swift type inference")
        # -parse-as-library forbids top-level statements even inside inactive #if/#else branches (Swift 6.4+):
        self.assertIn("func runMacDesktopCLI()", src)
        self.assertIn('paramBool(params, "auto_foreground", defaultVal: false)', src)
        self.assertNotIn('paramBool(params, "auto_foreground", defaultVal: true)', src)
        self.assertIsNone(
            re.search(r'^(?:if|for|while|switch|do|guard|exit|runServer)\b', src, flags=re.MULTILINE),
            "modot-mac-desktop.swift must contain zero top-level executable statements for -parse-as-library builds",
        )

        manifest = json.loads((ROOT / "desktop" / "release-files.json").read_text(encoding="utf-8"))
        self.assertIn("bin/modot-mac-desktop.swift", manifest["backendMac"])
        self.assertNotIn("bin/modot-mac-desktop.swift", manifest["backend"])
        self.assertIn("mac-desktop-host.cjs", manifest["desktopMac"])
        self.assertIn("mac-updater.cjs", manifest["desktopMac"])
        self.assertNotIn("mac-desktop-host.cjs", manifest["desktop"])
        self.assertNotIn("mac-updater.cjs", manifest["desktop"])

        self.assertTrue((ROOT / "desktop" / "mac-desktop-host.cjs").is_file())
        self.assertTrue((ROOT / "desktop" / "native" / "modot-mac-bridge.c").is_file())
        self.assertTrue((ROOT / "desktop" / "native" / "modot-napi-minimal.h").is_file())

        build_js = (ROOT / "desktop" / "scripts" / "build-macos.cjs").read_text(encoding="utf-8")
        self.assertIn("compileMacDesktopHelper", build_js)
        self.assertIn("arm64-apple-macos14.0", build_js)
        self.assertIn("-swift-version", build_js)
        self.assertIn("MODOT_DYLIB", build_js)
        self.assertIn("libmodot_mac_desktop.dylib", build_js)
        self.assertIn("mac-desktop-native.node", build_js)
        self.assertIn("runMacDesktopCLI()", build_js)
        self.assertIn("main.swift", build_js)
        self.assertIn("NSScreenCaptureUsageDescription", build_js)
        self.assertIn("NSAccessibilityUsageDescription", build_js)
        self.assertIn("cleanupLegacyApps", build_js)

        backend_py = (ROOT / "loop" / "platform" / "mac_desktop_backend.py").read_text(encoding="utf-8")
        self.assertIn("runMacDesktopCLI()", backend_py)
        self.assertIn("main.swift", backend_py)

        bridge_js = (ROOT / "desktop" / "bridge-v2.cjs").read_text(encoding="utf-8")
        self.assertIn("mac-desktop-host.cjs", bridge_js)
        self.assertIn("/mac-desktop/call", bridge_js)
        self.assertIn("/desktop-monitor/status", bridge_js)

        for mon_file in ("desktop-monitor.cjs", "browser-monitor.cjs"):
            mon_js = (ROOT / "desktop" / mon_file).read_text(encoding="utf-8")
            self.assertIn("type: 'panel'", mon_js, f"{mon_file} must use macOS panel window type")
            self.assertIn("acceptFirstMouse: true", mon_js, f"{mon_file} must enable acceptFirstMouse on macOS panel")
            self.assertIn("monitorPanelSync", mon_js, f"{mon_file} must delegate macOS monitor to native NSPanel")
            self.assertIn("monitorPanelHide", mon_js, f"{mon_file} must support native NSPanel hide")
        self.assertIn("macDesktopHost.shutdown()", bridge_js)

        monitor_js = (ROOT / "desktop" / "desktop-monitor.cjs").read_text(encoding="utf-8")
        self.assertIn("mac:", monitor_js)
        self.assertIn("setVisibleOnAllWorkspaces", monitor_js)
        self.assertIn("后台执行 · 不抢焦点", monitor_js)
        self.assertIn("dataUrl: body.dataUrl", monitor_js)
        self.assertIn("macDesktopHost", monitor_js)
        self.assertIn("pushHeaderState(true)", monitor_js)

        monitor_html = (ROOT / "desktop" / "browser-monitor.html").read_text(encoding="utf-8")
        self.assertIn("img-src blob: data:", monitor_html)

        monitor_preload = (ROOT / "desktop" / "browser-monitor-preload.cjs").read_text(encoding="utf-8")
        self.assertIn("hasLoadedPicture", monitor_preload)
        self.assertIn("bytesToDataUrl", monitor_preload)
        self.assertIn("payload.dataUrl", monitor_preload)

        dock_tsx = (ROOT / "desktop" / "renderer-v2" / "src" / "BackgroundTasksDock.tsx").read_text(encoding="utf-8")
        self.assertIn('startsWith("mac:")', dock_tsx)

        sign_js = (ROOT / "desktop" / "scripts" / "macos-sign.cjs").read_text(encoding="utf-8")
        self.assertIn("Modot Local Dev Signing", sign_js)
        self.assertIn("resolveSigningIdentity", sign_js)
        self.assertTrue((ROOT / "desktop" / "scripts" / "setup-macos-local-cert.sh").is_file())


if __name__ == "__main__":
    unittest.main()
