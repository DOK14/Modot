"""Offline Batch 14-19 review regressions for capture, coordinate projection and OCR."""
from __future__ import annotations

import io
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from PIL import Image

from loop import desktop_ocr as ocr, permissions as perm
from loop.desktop_cu import som_wgc as som
from tests.test_desktop_b16_scale_and_window import _B16ToolsTestBase, _make_png_data_url


class CaptureRegressions(_B16ToolsTestBase):
    @patch.object(perm, "authorize", return_value=None)
    def test_region_image_click_and_drag_are_distinct_from_full_window_auto(self, _auth):
        tid = "win:b20"
        self.win_mock.windows[tid] = dict(windowWidth=2400, windowHeight=1500)
        observe = self.registry.get("desktop_observe").fn
        act = self.registry.get("desktop_act").fn
        self.win_mock.observe_payloads[tid] = dict(
            image=dict(width=1200, height=750, data_url=_make_png_data_url(1200, 750, (10, 10, 10)))
        )
        observe(target_id=tid, capture="window")
        self.win_mock.observe_payloads[tid] = dict(
            snapshotVersion="sv_region",
            image=dict(width=400, height=300, imageScale=2, pointsPerPixel=.5,
                       data_url=_make_png_data_url(400, 300, (10, 10, 10)),
                       source=dict(captureMode="region", crop=[700, 400, 200, 150])),
        )
        obs = observe(target_id=tid, capture="region", crop_bounds=[700, 400, 200, 150], coordinate_grid=True)
        act(target_id=tid, action="click_at", x=60, y=80, coord_space="image", observe_after="none")
        click = self.win_mock.act_calls[-1][1]["input_steps"][0]
        self.assertEqual([click["x"], click["y"]], [730, 440])
        self.assertEqual(obs["coordinateGrid"]["normBounds"], [292, 267, 375, 367])
        act(target_id=tid, action="batch", input_steps=[
            dict(action="click", x=60, y=80),
            dict(action="drag", coord_space="image", **{"from": [20, 30], "to": [100, 150]}),
            dict(action="click", x=60, y=80, coord_space="window"),
        ], observe_after="none")
        auto, drag, window = self.win_mock.act_calls[-1][1]["input_steps"]
        self.assertEqual([auto["x"], auto["y"]], [120, 160])
        self.assertEqual((drag["from"], drag["to"]), ([710, 415], [750, 475]))
        self.assertEqual([window["x"], window["y"]], [60, 80])

    @patch.object(perm, "authorize", return_value=None)
    def test_live_rect_supersedes_focus_cache_for_norm_and_zoom_after_resize(self, _auth):
        tid = "win:fb21"
        self.win_mock.windows[tid] = dict(bounds=[0, 0, 1000, 600], windowWidth=1000, windowHeight=600)
        self.registry.get("desktop_observe")(dict(target_id=tid))
        self.win_mock.windows[tid].update(bounds=[0, 0, 2000, 1200], windowWidth=2000, windowHeight=1200)
        self.registry.get("desktop_act")(dict(target_id=tid, action="click_at", norm_x=500, norm_y=500,
                                               observe_after="none"))
        click = self.win_mock.act_calls[-1][1]["input_steps"][0]
        self.assertEqual((click["x"], click["y"]), (1000, 600))
        self.win_mock.windows[tid].update(bounds=[0, 0, 1500, 900], windowWidth=1500, windowHeight=900)
        self.registry.get("desktop_observe")(dict(target_id=tid, zoom_norm=[500, 500, 100]))
        self.assertEqual(self.win_mock.observe_calls[-1][1]["crop_bounds"], [600, 360, 300, 180])

    def test_mac_ax_bounds_already_relative_and_badges_use_local_image(self):
        res = dict(bounds=[-800, 200, 1200, 800], executionBackend="mac_host_desktop",
                   controls=[dict(elementId="ax", role="Button", name="Test", bounds=[320, 150, 16, 16],
                                  screenBounds=[-480, 350, 16, 16])],
                   image=dict(width=600, height=300, imageScale=3, pointsPerPixel=1 / 3,
                              data_url=_make_png_data_url(600, 300, (255, 255, 255)),
                              source=dict(captureMode="region", crop=[300, 100, 200, 100])))
        marks = som.attach_observe_som(self.sid, "mac:11:33", res)
        self.assertEqual([m["center"] for m in marks], [[328, 158]])
        rendered = Image.open(io.BytesIO(som.extract_data_url_bytes(res["image"]["data_url"]))).convert("RGB")
        self.assertNotEqual(rendered.getpixel((60, 150)), (255, 255, 255))
        self.assertEqual(rendered.getpixel((160, 56)), (255, 255, 255))


class WgcRegressions(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows PowerShell/WinRT only")
    def test_powershell_compiles_single_window_interop_without_capturing(self):
        script = som._WGC_PS_SCRIPT.split("Write-Output")[0] + """
$method = [ModotWgcSingleWindow].GetNestedType('IGraphicsCaptureItemInterop','NonPublic').GetMethod('CreateForWindow')
if (($method.GetMethodImplementationFlags() -band [Reflection.MethodImplAttributes]::PreserveSig) -eq 0) { exit 2 }
"""
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                timeout=12, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual(result.returncode, 0, result.stderr[:350])

    def test_wgc_timeout_is_not_proof_of_capture_protection(self):
        res = som.verify_or_fallback_bgra(
            7, bytes(4 * 10 * 10), 10, 10, encode_png=lambda *_: b"",
            affinity_fn=lambda _: dict(ok=True, protected=False),
            wgc_fn=lambda *a, **kw: dict(ok=False, errorCode="wgc_timeout"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["errorCode"], "wgc_timeout")
        self.assertFalse(res.get("captureProtected"))

    def test_failed_region_crop_never_returns_entire_window(self):
        res = som.verify_or_fallback_bgra(
            7, bytes(4 * 10 * 10), 10, 10, encode_png=lambda *_: b"", crop_bounds=[2, 3, 4, 4],
            affinity_fn=lambda _: dict(ok=True, protected=False),
            wgc_fn=lambda *a, **kw: dict(ok=True, pngBytes=b"undecodable", blankCheck={"kind": "ok"}))
        self.assertFalse(res["ok"])
        self.assertNotIn("pngBytes", res)


class OcrRegressions(unittest.TestCase):
    @patch.object(ocr, "IS_WINDOWS", True)
    def test_large_write_to_stalled_ready_worker_is_bounded(self):
        script = 'import time; print(\'{"ready":true}\',flush=True); time.sleep(2)'
        worker = ocr.WindowsOcrWorker(read_timeout_sec=.15)
        self.addCleanup(worker.close)
        worker._ps_launch_candidates = lambda _: [("test", [sys.executable, "-B", "-c", script])]
        with patch.object(ocr, "pad_png_for_ocr", return_value=(bytes(512 * 1024), 0)):
            start = time.monotonic()
            res = worker.recognize_png(b"synthetic")
            self.assertLess(time.monotonic() - start, 1.5)
        self.assertTrue(res.get("ocrTimeout"), res)
        self.assertIsNone(worker._proc)
        self.assertEqual(worker.restart_count, 1)

    @patch.object(ocr, "IS_WINDOWS", True)
    def test_cancelled_startup_does_not_run_another_ocr_engine(self):
        fallback = unittest.mock.Mock(return_value=dict(ok=True, lines=[]))
        worker = ocr.WindowsOcrWorker(fallback_ocr_fn=fallback)
        self.addCleanup(worker.close)
        worker._spawn_candidate_locked = lambda *a, **kw: (False, False, "cancelled")
        res = worker.recognize_png(b"synthetic", should_stop=lambda: True)
        fallback.assert_not_called()
        self.assertTrue(res.get("ocrCancelled"))


class MacContractRegressions(_B16ToolsTestBase):
    @patch.object(perm, "authorize", return_value=None)
    def test_snapshot_on_all_native_coordinate_routes_and_clipboard_backup_order(self, _auth):
        for action in ("scroll_read", "click_text", "click_at"):
            self.registry.get("desktop_act")(dict(target_id="mac:12:34", action=action, text="Search",
                                                    x=12, y=14, snapshot_version="sv_expected", observe_after="none"))
            self.assertEqual(self.mac_mock.act_calls[-1][1]["snapshot_version"], "sv_expected")
        swift = Path(__file__).resolve().parents[1] / "bin" / "modot-mac-desktop.swift"
        if not swift.exists():
            return
        source = swift.read_text(encoding="utf-8")
        for fn in ("handleActInput", "handleActClickText", "handleActScrollRead"):
            body = source.split(f"func {fn}(", 1)[1].split("\n}", 1)[0]
            self.assertIn("validateCoordinateSnapshot(", body, fn)
        from loop.desktop_backend import MacHostDesktopBackend
        backend = MacHostDesktopBackend()
        with patch.object(backend, "_call_native", return_value=({"ok": True}, "mock")) as call:
            backend.act("mac:12:34", action="scroll_read", snapshot_version="sv_expected")
            self.assertEqual(call.call_args.args[1]["snapshot_version"], "sv_expected")
        paste = source.split("func pasteTextViaClipboard(", 1)[1].split("\n}", 1)[0]
        self.assertLess(paste.index("let beforeCount"), paste.index("backupPasteboard(pb)"))
        self.assertIn("pb.changeCount == clearedCount", paste)
        self.assertLess(paste.index("!backup.truncated"), paste.index("pb.clearContents()"))
        self.assertLess(paste.index("guard pb.changeCount == beforeCount"), paste.index("pb.clearContents()"))
