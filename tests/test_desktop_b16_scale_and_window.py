#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch 16 Computer Use Tests: M2-1 (Screenshot Normalization & Coordinate Remapping),
M2-8 (Window Management Primitives & Close Confirmation Gate), and M2-6 (Python-side Mac Alignment).
"""
from __future__ import annotations

import base64
import ctypes
import io
import os
from pathlib import Path
import random
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import desktop_backend as DB
from loop import desktop_helper as DH
from loop import desktop_tools as DT
from loop import image_evidence as IE
from loop import permissions as PERM
from loop import tools as TOOLS
from loop import workbench as W
from loop.desktop_cu import visual_grid as VG
from loop.provider import Msg


def _make_realistic_ui_image(width: int, height: int) -> Image.Image:
    """Build a deterministic synthetic desktop UI frame with smooth 2D gradients, photo-like detail, and UI widgets."""
    rng = random.Random(42)
    tile_w, tile_h = 320, 180
    raw = bytearray(tile_w * tile_h * 3)
    for y in range(tile_h):
        for x in range(tile_w):
            i = (y * tile_w + x) * 3
            raw[i] = min(255, max(0, int(35 + 160 * x / tile_w + 40 * (y / tile_h) + rng.randint(-14, 14))))
            raw[i + 1] = min(255, max(0, int(45 + 140 * y / tile_h + 30 * ((x ^ y) % 19) / 19 + rng.randint(-14, 14))))
            raw[i + 2] = min(255, max(0, int(75 + 120 * (1 - x / tile_w) + rng.randint(-14, 14))))
    im = Image.frombytes("RGB", (tile_w, tile_h), bytes(raw)).resize((width, height), Image.Resampling.BICUBIC)
    draw = ImageDraw.Draw(im)
    # Sidebar & crisp UI chrome
    sb_w = max(80, width // 6)
    draw.rectangle([0, 0, sb_w, height], fill=(22, 26, 34))
    for i in range(12):
        y0 = 24 + i * max(28, height // 16)
        draw.rectangle([16, y0, sb_w - 16, y0 + 20], fill=(42 + (i * 9) % 70, 56 + (i * 11) % 70, 78 + (i * 7) % 60))
    # Content cards & buttons
    for row in range(4):
        for col in range(5):
            cx = sb_w + 30 + col * ((width - sb_w - 60) // 5)
            cy = 40 + row * ((height - 80) // 4)
            cw = max(40, (width - sb_w - 120) // 6)
            ch = max(30, (height - 140) // 5)
            draw.rectangle([cx, cy, cx + cw, cy + ch], outline=(230, 236, 245), width=2)
            draw.text((cx + 10, cy + 10), f"Button {row}-{col}", fill=(245, 248, 255))
    return im


def _image_to_png_bytes(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _image_to_bgra_bytes(im: Image.Image) -> bytes:
    rgba = im.convert("RGBA")
    r, g, b, a = rgba.split()
    return Image.merge("RGBA", (b, g, r, a)).tobytes()


def _make_png_data_url(
    width: int,
    height: int,
    bg: tuple[int, int, int],
    rect: tuple[int, int, int, int, tuple[int, int, int]] | None = None,
) -> str:
    im = Image.new("RGB", (width, height), bg)
    if rect is not None:
        x0, y0, x1, y1, col = rect
        ImageDraw.Draw(im).rectangle([x0, y0, x1, y1], fill=col)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _estimate_image_tokens(width: int, height: int) -> int:
    """Standard vision tile token estimate (~(w*h)/750 tokens per image)."""
    return max(1, int(round((width * height) / 750.0)))


class _DummySession:
    def __init__(self, session_dir: Path, run_id: str = "run_b16_1") -> None:
        self.dir = session_dir
        self.run_id = run_id
        self.task_input = {"id": "task_b16"}
        self.provider = None
        self.executor_core = None


class _MockScaledHostBackend(DB.DesktopBackend):
    """Configurable mock host desktop backend for Windows (`win:...`) and Mac (`mac:...`) tests."""

    def __init__(self, *, name: str = "mock_b16_host", prefix: str = "win:") -> None:
        self.name = name
        self.isolated_input = False
        self._prefix = prefix
        self.windows: dict[str, dict] = {}
        self.observe_payloads: dict[str, dict] = {}
        self.diff_frames: list[dict] = []
        self._diff_idx = 0
        self.act_calls: list[tuple[str, dict]] = []
        self.manage_calls: list[tuple[str, str, dict]] = []
        self.observe_calls: list[tuple[str, dict]] = []

    def owns_target(self, target_id: str) -> bool:
        return str(target_id or "").startswith(self._prefix)

    def get_window_identity(self, target_id: str) -> dict:
        return dict(self.windows.get(target_id) or {})

    def get_window_rect(self, target_id: str, **_kw) -> dict:
        meta = self.windows.get(target_id) or {}
        w = int(meta.get("windowWidth") or 1920)
        h = int(meta.get("windowHeight") or 1080)
        return {"ok": True, "rect": [0, 0, w, h], "width": w, "height": h, "bounds": {"x": 0, "y": 0, "w": w, "h": h}}

    def capture_monitor_frame(self, target_id: str, *, max_width: int = 1280) -> dict:
        if not self.diff_frames:
            return {"ok": False, "errorCode": "no_frame"}
        item = dict(self.diff_frames[min(self._diff_idx, len(self.diff_frames) - 1)])
        self._diff_idx += 1
        return item

    def observe(self, target_id: str, **kwargs) -> dict:
        self.observe_calls.append((target_id, dict(kwargs)))
        custom = dict(self.observe_payloads.get(target_id) or {})
        meta = dict(self.windows.get(target_id) or {})
        out = dict(meta)
        out.update(custom)
        out.setdefault("ok", True)
        out.setdefault("targetId", target_id)
        out.setdefault("snapshotVersion", "sv_b16_1")
        out.setdefault("title", meta.get("title", "ScaledTarget"))
        out.setdefault("windowState", "visible")
        out.setdefault("controls", [])
        out.setdefault("controlCount", len(out["controls"]))
        return out

    def manage_window(
        self,
        target_id: str,
        action: str,
        *,
        x: int | None = None,
        y: int | None = None,
        width: int | None = None,
        height: int | None = None,
        should_stop=None,
    ) -> dict:
        params = {"x": x, "y": y, "width": width, "height": height}
        self.manage_calls.append((target_id, action, params))
        meta = self.windows.setdefault(target_id, {"windowWidth": 1200, "windowHeight": 800})
        cur_x = int(x) if x is not None else int(meta.get("x") or 100)
        cur_y = int(y) if y is not None else int(meta.get("y") or 100)
        cur_w = int(width) if width is not None else int(meta.get("windowWidth") or 1200)
        cur_h = int(height) if height is not None else int(meta.get("windowHeight") or 800)
        if action == "maximize":
            cur_x, cur_y, cur_w, cur_h = 0, 0, 1920, 1080
        meta["x"], meta["y"], meta["windowWidth"], meta["windowHeight"] = cur_x, cur_y, cur_w, cur_h
        rect = {"x": cur_x, "y": cur_y, "width": cur_w, "height": cur_h}
        bounds = {"x": cur_x, "y": cur_y, "w": cur_w, "h": cur_h}
        return {
            "ok": True,
            "action": action,
            "status": f"{action}_ok",
            "targetId": target_id,
            "rect": rect,
            "bounds": bounds,
            "windowBounds": bounds,
            "windowState": ("closed" if action == "close" else ("minimized" if action == "minimize" else "visible")),
            "inputOccupied": False,
            "isolatedInput": False,
        }

    def act(self, target_id: str, **kwargs) -> dict:
        self.act_calls.append((target_id, dict(kwargs)))
        meta = self.windows.get(target_id) or {}
        w = int(meta.get("windowWidth") or 1920)
        h = int(meta.get("windowHeight") or 1080)
        return {
            "ok": True,
            "status": "completed_by_host_input" if kwargs.get("input_steps") else "control_acted",
            "inputOccupied": bool(kwargs.get("input_steps")),
            "title": meta.get("title", "ScaledTarget"),
            "windowBounds": {"x": 0, "y": 0, "w": w, "h": h},
        }


class _B16ToolsTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="modot-b16-test-")
        self.data_root = Path(self._tmp.name) / "data"
        self.project_root = Path(self._tmp.name) / "proj"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.project_root.mkdir(parents=True, exist_ok=True)
        self._data_patch = patch.object(W.P, "data_root", return_value=self.data_root)
        self._data_patch.start()
        self.addCleanup(self._data_patch.stop)
        self.addCleanup(self._tmp.cleanup)

        self.sid = f"conv_b16_{int(time.time() * 1000)}_{os.getpid()}"
        self.run_id = "run_b16_001"
        self.session_dir = self.data_root / "runs" / self.sid
        self.session_dir.mkdir(parents=True, exist_ok=True)

        work_res = {
            "id": "res_b16",
            "kind": "code",
            "name": "proj",
            "path": str(self.project_root),
            "permission": "read",
            "write": True,
        }

        def _reg(reg):
            reg["threads"][self.sid] = {
                "id": self.sid,
                "projectless": True,
                "resourceIds": ["res_b16"],
                "workResource": work_res,
                "resourceSnapshot": {"resources": [work_res]},
            }

        W.change_registry(_reg)
        self.session = _DummySession(self.session_dir, self.run_id)
        self.registry = TOOLS.Registry()
        DT.install(self.session, self.project_root, self.registry)
        DT._clear_session_desktop_cache(self.sid)
        self.addCleanup(DT._clear_session_desktop_cache, self.sid)

        self.win_mock = _MockScaledHostBackend(name="host_desktop", prefix="win:")
        self.mac_mock = _MockScaledHostBackend(name="mac_host_desktop", prefix="mac:")
        DB.register_backend("test_b16_win", self.win_mock)
        DB.register_backend("test_b16_mac", self.mac_mock)
        self.addCleanup(DB.unregister_backend, "test_b16_win")
        self.addCleanup(DB.unregister_backend, "test_b16_mac")

        self._tok = TOOLS.set_call({"sessionId": self.sid, "runId": self.run_id, "actionId": "act_b16_init"})
        self.addCleanup(TOOLS.reset_call, self._tok)

    def _set_mode(self, mode: str) -> None:
        cur = PERM.profile(self.sid)
        PERM.change_preset(
            {"mode": mode, "sandboxDraft": False, "confirm": (mode == "full"), "expectedRevision": cur["revision"]},
            session=self.sid,
        )

    def _run_expecting_pending(
        self,
        fn,
        *,
        expected_kind: str = "desktop-act",
        decision: str = "deny",
        action_id: str = "act_b16_pending",
    ) -> tuple[dict, object, Exception | None]:
        seen_ids = {row["id"] for row in PERM.listing(session=self.sid)}
        res_box: list[object] = []
        err_box: list[Exception] = []

        def _worker() -> None:
            tok = TOOLS.set_call({"sessionId": self.sid, "runId": self.run_id, "actionId": action_id})
            try:
                res_box.append(fn())
            except Exception as exc:  # noqa: BLE001
                err_box.append(exc)
            finally:
                TOOLS.reset_call(tok)

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        pending = None
        for _ in range(80):
            for row in PERM.listing(session=self.sid):
                if row["id"] in seen_ids:
                    continue
                if row.get("state") == "pending" and (row.get("action") or {}).get("kind") == expected_kind:
                    pending = row
                    break
            if pending is not None:
                break
            if not th.is_alive():
                break
            time.sleep(0.03)
        self.assertIsNotNone(pending, f"Expected pending approval kind={expected_kind}, got err={err_box}, res={res_box}")
        code, _ = PERM.route("POST", [pending["id"]], {"decision": decision, "fingerprint": pending["fingerprint"]})
        self.assertEqual(code, 200)
        th.join(timeout=4.0)
        self.assertFalse(th.is_alive())
        return pending, (res_box[0] if res_box else None), (err_box[0] if err_box else None)


class TestM21ScreenshotNormalization(unittest.TestCase):
    """M2-1: Long-edge cap (<=1568), JPEG/WebP/PNG encoding, >=50% byte & token savings, fallback."""

    def test_4k_2k_1080p_normalization_exact_scale_and_50pct_reduction(self) -> None:
        cases = [
            ("4K", 3840, 2160, 1568, 882),
            ("2K", 2560, 1440, 1568, 882),
            ("1080p", 1920, 1080, 1568, 882),
        ]
        for label, win_w, win_h, exp_w, exp_h in cases:
            with self.subTest(res=label):
                im = _make_realistic_ui_image(win_w, win_h)
                raw_png = _image_to_png_bytes(im)

                # Default JPEG (quality 82, max_long_edge=1568)
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("HARNESS_DESKTOP_MAX_IMAGE_EDGE", None)
                    os.environ.pop("HARNESS_DESKTOP_IMAGE_FORMAT", None)
                    norm_jpg = VG.normalize_screenshot_bytes(raw_png, window_width=win_w, window_height=win_h)

                self.assertEqual(norm_jpg["imageWidth"], exp_w)
                self.assertEqual(norm_jpg["imageHeight"], exp_h)
                self.assertLessEqual(max(norm_jpg["imageWidth"], norm_jpg["imageHeight"]), 1568)
                self.assertEqual(norm_jpg["windowWidth"], win_w)
                self.assertEqual(norm_jpg["windowHeight"], win_h)
                self.assertAlmostEqual(norm_jpg["imageScale"], exp_w / win_w, places=6)
                self.assertAlmostEqual(norm_jpg["pointsPerPixel"], win_w / exp_w, places=6)
                self.assertAlmostEqual(norm_jpg["imageScale"] * norm_jpg["pointsPerPixel"], 1.0, places=6)
                self.assertEqual(norm_jpg["mime"], "image/jpeg")
                self.assertEqual(norm_jpg["format"], "JPEG")
                self.assertTrue(norm_jpg["data_url"].startswith("data:image/jpeg;base64,"))

                # Aspect ratio exactness
                orig_ar = win_w / win_h
                new_ar = norm_jpg["imageWidth"] / norm_jpg["imageHeight"]
                self.assertAlmostEqual(orig_ar, new_ar, places=3)

                # Verify >= 50% byte reduction for 4K and 2K (and significant savings on 1080p)
                byte_reduction = 1.0 - (norm_jpg["bytes"] / len(raw_png))
                tok_before = _estimate_image_tokens(win_w, win_h)
                tok_after = _estimate_image_tokens(norm_jpg["imageWidth"], norm_jpg["imageHeight"])
                tok_reduction = 1.0 - (tok_after / tok_before)
                if label in {"4K", "2K"}:
                    self.assertGreaterEqual(byte_reduction, 0.50, f"{label} JPEG byte reduction {byte_reduction:.2%} < 50%")
                    self.assertGreaterEqual(tok_reduction, 0.50, f"{label} token reduction {tok_reduction:.2%} < 50%")
                else:
                    self.assertGreater(byte_reduction, 0.30, f"{label} JPEG byte reduction too low")

                # Verify WebP encoding via HARNESS_DESKTOP_IMAGE_FORMAT=webp
                with patch.dict(os.environ, {"HARNESS_DESKTOP_IMAGE_FORMAT": "webp"}):
                    norm_webp = VG.normalize_screenshot_bytes(raw_png, window_width=win_w, window_height=win_h)
                self.assertEqual(norm_webp["mime"], "image/webp")
                self.assertEqual(norm_webp["format"], "WEBP")
                self.assertEqual(norm_webp["imageWidth"], exp_w)
                self.assertEqual(norm_webp["imageHeight"], exp_h)
                if label in {"4K", "2K"}:
                    webp_reduction = 1.0 - (norm_webp["bytes"] / len(raw_png))
                    self.assertGreaterEqual(webp_reduction, 0.50, f"{label} WebP byte reduction {webp_reduction:.2%} < 50%")

    def test_disable_downscaling_with_zero_and_png_fallback_when_encoder_unavailable(self) -> None:
        im = _make_realistic_ui_image(2560, 1440)
        raw_png = _image_to_png_bytes(im)

        # HARNESS_DESKTOP_MAX_IMAGE_EDGE=0 disables downscaling while still honoring format
        with patch.dict(os.environ, {"HARNESS_DESKTOP_MAX_IMAGE_EDGE": "0", "HARNESS_DESKTOP_IMAGE_FORMAT": "jpeg"}):
            norm = VG.normalize_screenshot_bytes(raw_png, window_width=2560, window_height=1440)
        self.assertEqual((norm["imageWidth"], norm["imageHeight"]), (2560, 1440))
        self.assertAlmostEqual(norm["imageScale"], 1.0, places=6)
        self.assertAlmostEqual(norm["pointsPerPixel"], 1.0, places=6)
        self.assertEqual(norm["mime"], "image/jpeg")

        # Graceful fallback to PNG if PIL encoder raises on JPEG
        real_save = Image.Image.save

        def _fail_jpeg(self_im, fp, format=None, **kw):
            if str(format or "").upper() == "JPEG":
                raise OSError("jpeg encoder missing")
            return real_save(self_im, fp, format=format, **kw)

        with patch.object(Image.Image, "save", _fail_jpeg):
            fb = VG.normalize_screenshot_bytes(raw_png, window_width=2560, window_height=1440, image_format="jpeg")
        self.assertEqual(fb["mime"], "image/png")
        self.assertEqual(fb["format"], "PNG")
        self.assertEqual((fb["imageWidth"], fb["imageHeight"]), (1568, 882))
        self.assertTrue(fb["data_url"].startswith("data:image/png;base64,"))

        # Graceful fallback when PIL cannot open/decode at all
        with patch.object(Image, "open", side_effect=ImportError("no pillow")):
            fb2 = VG.normalize_screenshot_bytes(raw_png, window_width=2560, window_height=1440, orig_width=2560, orig_height=1440)
        self.assertEqual(fb2["mime"], "image/png")
        self.assertEqual(fb2["format"], "PNG")
        self.assertEqual(fb2["bytes"], len(raw_png))
        self.assertEqual((fb2["imageWidth"], fb2["imageHeight"]), (2560, 1440))

    def test_overlay_coordinate_grid_preserves_jpeg_and_webp_formats(self) -> None:
        im = _make_realistic_ui_image(800, 600)
        raw_png = _image_to_png_bytes(im)
        jpg = VG.normalize_screenshot_bytes(raw_png, window_width=800, window_height=600, image_format="jpeg")
        webp = VG.normalize_screenshot_bytes(raw_png, window_width=800, window_height=600, image_format="webp")
        png = VG.normalize_screenshot_bytes(raw_png, window_width=800, window_height=600, image_format="png")

        self.assertTrue(VG.overlay_coordinate_grid(jpg["data_url"]).startswith("data:image/jpeg;base64,"))
        self.assertTrue(VG.overlay_coordinate_grid(webp["data_url"]).startswith("data:image/webp;base64,"))
        self.assertTrue(VG.overlay_coordinate_grid(png["data_url"]).startswith("data:image/png;base64,"))

    @unittest.skipUnless(sys.platform == "win32", "Windows helper observe_window capture test")
    def test_uia_observe_window_emits_scale_metadata_on_image_and_top_level(self) -> None:
        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        im_4k = _make_realistic_ui_image(3840, 2160)
        bgra = _image_to_bgra_bytes(im_4k)

        def _fake_get_dibits(_hdc, _hbmp, _start, lines, buf_ptr, _bmi, _usage):
            ctypes.memmove(ctypes.addressof(buf_ptr), bgra, len(bgra))
            return int(lines)

        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH._user32, "GetForegroundWindow", return_value=1234), \
             patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
             patch.object(DH._user32, "PrintWindow", return_value=1), \
             patch.object(DH._user32, "GetDC", return_value=11), \
             patch.object(DH._user32, "ReleaseDC", return_value=1), \
             patch.object(DH._gdi32, "CreateCompatibleDC", return_value=22), \
             patch.object(DH._gdi32, "CreateCompatibleBitmap", return_value=33), \
             patch.object(DH._gdi32, "SelectObject", return_value=44), \
             patch.object(DH._gdi32, "DeleteObject", return_value=1), \
             patch.object(DH._gdi32, "DeleteDC", return_value=1), \
             patch.object(DH._gdi32, "GetDIBits", side_effect=_fake_get_dibits), \
             patch.object(DH, "_window_rect", return_value=[0, 0, 3840, 2160]), \
             patch.object(DH, "_window_title", return_value="HighDpiApp"), \
             patch.object(DH, "_window_class", return_value="TestWnd"), \
             patch.object(DH, "_is_process_elevated", return_value=False), \
             patch.object(engine, "_show_background_hud", return_value=None):
            engine._uia_ptr = 0  # skip live COM walk
            obs = engine.observe_window(hwnd=1234, capture="window", ocr="off")

        self.assertTrue(obs["ok"], obs)
        img = obs["image"]
        for container in (obs, img):
            self.assertEqual(container["imageWidth"], 1568)
            self.assertEqual(container["imageHeight"], 882)
            self.assertEqual(container["windowWidth"], 3840)
            self.assertEqual(container["windowHeight"], 2160)
            self.assertAlmostEqual(container["imageScale"], 1568 / 3840, places=6)
            self.assertAlmostEqual(container["pointsPerPixel"], 3840 / 1568, places=6)
            self.assertEqual(container["mime"], "image/jpeg")
            self.assertEqual(container["format"], "JPEG")
        self.assertTrue(img["name"].endswith(".jpg"))


class TestM21CoordinateRemappingAndDiff(_B16ToolsTestBase):
    """M2-1: 20-button grid click accuracy across 4K/2K/1080p, no double-scaling on norm_x/y, diffBounds, Mac Retina."""

    def test_grid_accuracy_and_coord_space_modes(self) -> None:
        resolutions = [
            ("4K", "win:4001", 3840, 2160),
            ("2K", "win:2001", 2560, 1440),
            ("1080p", "win:1080", 1920, 1080),
        ]
        obs_fn = self.registry.get("desktop_observe").fn
        act_fn = self.registry.get("desktop_act").fn

        with patch.object(PERM, "authorize", return_value=None):
            for label, tid, win_w, win_h in resolutions:
                with self.subTest(res=label):
                    im = _make_realistic_ui_image(win_w, win_h)
                    norm = VG.normalize_screenshot_bytes(_image_to_png_bytes(im), window_width=win_w, window_height=win_h)
                    self.win_mock.windows[tid] = {
                        "title": f"App_{label}",
                        "pid": 5000 + win_w,
                        "hwnd": int(tid.split(":")[1], 16),
                        "processExe": "C:/Apps/target.exe",
                        "windowWidth": win_w,
                        "windowHeight": win_h,
                    }
                    self.win_mock.observe_payloads[tid] = {
                        "bounds": {"x": 0, "y": 0, "w": win_w, "h": win_h},
                        "windowWidth": win_w,
                        "windowHeight": win_h,
                        "imageWidth": norm["imageWidth"],
                        "imageHeight": norm["imageHeight"],
                        "imageScale": norm["imageScale"],
                        "pointsPerPixel": norm["pointsPerPixel"],
                        "mime": norm["mime"],
                        "format": norm["format"],
                        "image": {
                            "name": f"cap_{label}.jpg",
                            "bytes": norm["bytes"],
                            "hash": norm["hash"],
                            "mime": norm["mime"],
                            "format": norm["format"],
                            "width": norm["imageWidth"],
                            "height": norm["imageHeight"],
                            "imageWidth": norm["imageWidth"],
                            "imageHeight": norm["imageHeight"],
                            "windowWidth": win_w,
                            "windowHeight": win_h,
                            "imageScale": norm["imageScale"],
                            "pointsPerPixel": norm["pointsPerPixel"],
                            "data_url": norm["data_url"],
                            "source": {"kind": "desktop-capture", "targetId": tid, "captureMode": "window"},
                        },
                    }
                    obs = obs_fn(target_id=tid, capture="window")
                    self.assertTrue(obs["ok"])
                    self.assertAlmostEqual(obs["imageScale"], norm["imageScale"], places=6)

                    # 20 fixed-button grid positions (5 cols x 4 rows across entire window)
                    xs = [int(round(win_w * f)) for f in (0.05, 0.25, 0.50, 0.75, 0.95)]
                    ys = [int(round(win_h * f)) for f in (0.10, 0.35, 0.65, 0.90)]
                    buttons = [(bx, by) for by in ys for bx in xs]
                    self.assertEqual(len(buttons), 20)

                    pixel_hits = 0
                    norm_hits = 0
                    for bx, by in buttons:
                        # 1) Model reads pixel coordinates from the downscaled 1568x882 screenshot
                        img_x = int(round(bx * norm["imageScale"]))
                        img_y = int(round(by * (norm["imageHeight"] / win_h)))
                        r_px = act_fn(target_id=tid, action="click_at", x=img_x, y=img_y)
                        self.assertTrue(r_px["ok"])
                        sent_step = self.win_mock.act_calls[-1][1]["input_steps"][0]
                        dx = abs(sent_step["x"] - bx)
                        dy = abs(sent_step["y"] - by)
                        if dx <= 2 and dy <= 2:
                            pixel_hits += 1

                        # 2) Model returns norm_x / norm_y (0-1000) -> direct window mapping, ZERO double-scaling!
                        nx = int(round(bx * 1000.0 / win_w))
                        ny = int(round(by * 1000.0 / win_h))
                        exp_nx, exp_ny = VG.resolve_normalized_xy(nx, ny, win_w, win_h)
                        r_nm = act_fn(target_id=tid, action="click_at", norm_x=nx, norm_y=ny)
                        self.assertTrue(r_nm["ok"])
                        sent_norm = self.win_mock.act_calls[-1][1]["input_steps"][0]
                        self.assertEqual((sent_norm["x"], sent_norm["y"]), (exp_nx, exp_ny))
                        if abs(sent_norm["x"] - bx) <= 3 and abs(sent_norm["y"] - by) <= 3:
                            norm_hits += 1

                    self.assertGreaterEqual(pixel_hits / 20.0, 0.95, f"{label} pixel hit rate {pixel_hits}/20 < 95%")
                    self.assertGreaterEqual(norm_hits / 20.0, 0.95, f"{label} norm hit rate {norm_hits}/20 < 95%")

                    # 3) coord_space="window" skips remapping verbatim
                    act_fn(target_id=tid, action="click_at", x=1234, y=777, coord_space="window")
                    ws_step = self.win_mock.act_calls[-1][1]["input_steps"][0]
                    self.assertEqual((ws_step["x"], ws_step["y"]), (1234, 777))

                    # 4) Out-of-range pixel coords clamp cleanly to [0, win_w-1] / [0, win_h-1]
                    act_fn(target_id=tid, action="click_at", x=9999, y=9999)
                    cl_hi = self.win_mock.act_calls[-1][1]["input_steps"][0]
                    self.assertEqual((cl_hi["x"], cl_hi["y"]), (win_w - 1, win_h - 1))
                    act_fn(target_id=tid, action="click_at", x=-50, y=-20)
                    cl_lo = self.win_mock.act_calls[-1][1]["input_steps"][0]
                    self.assertEqual((cl_lo["x"], cl_lo["y"]), (0, 0))

                    # 5) input_steps: mixed pixel, norm, drag, and per-step coord_space="window"
                    act_fn(
                        target_id=tid,
                        input_steps=[
                            {"action": "click", "x": 784, "y": 441},
                            {"action": "click", "norm_x": 500, "norm_y": 500},
                            {"action": "drag", "from": [196, 110], "to": [784, 441]},
                            {"action": "click", "x": 300, "y": 200, "coord_space": "window"},
                        ],
                    )
                    sent_multi = self.win_mock.act_calls[-1][1]["input_steps"]
                    self.assertLessEqual(abs(sent_multi[0]["x"] - win_w // 2), 2)
                    self.assertLessEqual(abs(sent_multi[0]["y"] - win_h // 2), 2)
                    self.assertEqual((sent_multi[1]["x"], sent_multi[1]["y"]), (win_w // 2, win_h // 2))
                    self.assertLessEqual(abs(sent_multi[2]["from"][0] - win_w // 8), 3)
                    self.assertLessEqual(abs(sent_multi[2]["to"][0] - win_w // 2), 2)
                    self.assertEqual((sent_multi[3]["x"], sent_multi[3]["y"]), (300, 200))

    def test_region_observe_does_not_overwrite_full_window_scale_cache(self) -> None:
        tid = "win:4099"
        self.win_mock.windows[tid] = {"title": "Canvas4K", "pid": 4099, "hwnd": 0x4099, "windowWidth": 3840, "windowHeight": 2160}
        self.win_mock.observe_payloads[tid] = {
            "bounds": {"x": 0, "y": 0, "w": 3840, "h": 2160},
            "windowWidth": 3840,
            "windowHeight": 2160,
            "imageWidth": 1568,
            "imageHeight": 882,
            "imageScale": 1568 / 3840,
            "pointsPerPixel": 3840 / 1568,
            "image": {"width": 1568, "height": 882, "mime": "image/jpeg", "format": "JPEG", "data_url": "data:image/jpeg;base64,AA==", "source": {"kind": "desktop-capture", "targetId": tid, "captureMode": "window"}},
        }
        obs_fn = self.registry.get("desktop_observe").fn
        act_fn = self.registry.get("desktop_act").fn
        with patch.object(PERM, "authorize", return_value=None):
            obs_fn(target_id=tid, capture="window")
            # Now run a 2x zoomed region capture (imageScale=2.0 for the crop)
            self.win_mock.observe_payloads[tid] = {
                "bounds": {"x": 0, "y": 0, "w": 3840, "h": 2160},
                "windowWidth": 3840,
                "windowHeight": 2160,
                "imageWidth": 400,
                "imageHeight": 300,
                "imageScale": 2.0,
                "pointsPerPixel": 0.5,
                "image": {"width": 400, "height": 300, "mime": "image/jpeg", "format": "JPEG", "data_url": "data:image/jpeg;base64,BB==", "source": {"kind": "desktop-capture", "targetId": tid, "captureMode": "region"}},
            }
            obs_fn(target_id=tid, capture="region", crop_bounds=[100, 100, 200, 150], zoom_scale=2.0)
            # Subsequent full-window pixel click must still use 1568/3840 scale, NOT region 2.0!
            act_fn(target_id=tid, action="click_at", x=784, y=441)
            step = self.win_mock.act_calls[-1][1]["input_steps"][0]
            self.assertEqual((step["x"], step["y"]), (1920, 1080))

    def test_diff_bounds_remapped_from_1280px_frame_to_4k_and_2k_with_desktop_capture_source(self) -> None:
        act_fn = self.registry.get("desktop_act").fn
        for label, tid, win_w, win_h in (("4K", "win:4400", 3840, 2160), ("2K", "win:2200", 2560, 1440)):
            with self.subTest(res=label):
                self.win_mock.windows[tid] = {"title": f"DiffApp_{label}", "pid": 6000 + win_w, "hwnd": int(tid.split(":")[1], 16), "windowWidth": win_w, "windowHeight": win_h}
                # capture_monitor_frame(max_width=1280) returns 1280x720 frames while windowBounds is 4K or 2K
                frame_w, frame_h = 1280, 720
                pre_url = _make_png_data_url(frame_w, frame_h, (24, 28, 36))
                # Draw a changed rectangle at frame coords [320, 180, 520, 300] (25%..40.6% X, 25%..41.7% Y)
                post_url = _make_png_data_url(frame_w, frame_h, (24, 28, 36), rect=(320, 180, 520, 300, (240, 90, 40)))
                wb = {"x": 0, "y": 0, "w": win_w, "h": win_h}
                self.win_mock.diff_frames = [
                    {"ok": True, "dataUrl": pre_url, "width": frame_w, "height": frame_h, "windowBounds": wb},
                    {"ok": True, "dataUrl": post_url, "width": frame_w, "height": frame_h, "windowBounds": wb},
                ]
                self.win_mock._diff_idx = 0

                with patch.object(PERM, "authorize", return_value=None), \
                     patch.object(DT.time, "sleep", side_effect=lambda _s: None):
                    res = act_fn(target_id=tid, action="click", norm_x=500, norm_y=500, observe_after="diff")

                self.assertTrue(res["ok"], res)
                diff_obs = res["diffObservation"]
                self.assertTrue(diff_obs["changed"])
                self.assertEqual(diff_obs["windowWidth"], win_w)
                self.assertEqual(diff_obs["windowHeight"], win_h)
                # Expected true window box of the changed rectangle (plus pad=28 scaled up)
                scale_x = win_w / frame_w
                scale_y = win_h / frame_h
                exp_x0 = int(round((320 - 28) * scale_x))
                exp_y0 = int(round((180 - 28) * scale_y))
                exp_x1 = int(round((521 + 28) * scale_x))
                exp_y1 = int(round((301 + 28) * scale_y))
                db = diff_obs["diffBounds"]
                # Verify diffBounds is in real 4K/2K window coordinates (NOT 1280px frame space!)
                self.assertLessEqual(abs(db[0] - exp_x0), int(scale_x) + 3)
                self.assertLessEqual(abs(db[1] - exp_y0), int(scale_y) + 3)
                self.assertLessEqual(abs((db[0] + db[2]) - exp_x1), int(scale_x) + 3)
                self.assertLessEqual(abs((db[1] + db[3]) - exp_y1), int(scale_y) + 3)
                self.assertGreater(db[0], 500)  # Must clearly be > frame x0 (292)

                # Batch 14 source={"kind": "desktop-capture"} MUST stay intact and prunable!
                img = res["image"]
                self.assertEqual(img["source"]["kind"], "desktop-capture")
                self.assertEqual(img["source"]["captureMode"], "diff")
                self.assertEqual(img["source"]["targetId"], tid)
                self.assertEqual(img["source"]["diffBounds"], db)
                m_img = IE.model_message(img, "diff_b16", self.run_id)
                self.assertEqual(m_img.image_action["source"]["kind"], "desktop-capture")


class TestM26MacRetinaAndAlignment(_B16ToolsTestBase):
    """M2-1 Mac Retina coordinate mapping + M2-6 Python-side alignment for mac:... targets."""

    def test_mac_retina_and_downscaled_coordinate_mapping_without_double_scaling(self) -> None:
        obs_fn = self.registry.get("desktop_observe").fn
        act_fn = self.registry.get("desktop_act").fn

        cases = [
            # Native 2x Retina (pointsPerPixel=0.5, imageScale=2.0)
            ("mac:500:101", 1440, 900, 2880, 1800, 2.0, 0.5, 1440, 900, 720, 450),
            # Retina downscaled to 1568 long edge
            ("mac:500:102", 1440, 900, 1568, 980, 1568 / 1440, 1440 / 1568, 784, 490, 720, 450),
        ]
        with patch.object(PERM, "authorize", return_value=None):
            for tid, win_w, win_h, img_w, img_h, img_scale, ppp, px_in, py_in, exp_x, exp_y in cases:
                with self.subTest(tid=tid):
                    self.mac_mock.windows[tid] = {"title": "MacApp", "pid": 500, "windowWidth": win_w, "windowHeight": win_h}
                    self.mac_mock.observe_payloads[tid] = {
                        "bounds": {"x": 50, "y": 50, "w": win_w, "h": win_h},
                        "windowWidth": win_w,
                        "windowHeight": win_h,
                        "imageWidth": img_w,
                        "imageHeight": img_h,
                        "imageScale": img_scale,
                        "pointsPerPixel": ppp,
                        "mime": "image/jpeg",
                        "format": "JPEG",
                        "image": {
                            "name": "mac_cap.jpg",
                            "width": img_w,
                            "height": img_h,
                            "imageWidth": img_w,
                            "imageHeight": img_h,
                            "windowWidth": win_w,
                            "windowHeight": win_h,
                            "imageScale": img_scale,
                            "pointsPerPixel": ppp,
                            "mime": "image/jpeg",
                            "format": "JPEG",
                            "bytes": 1200,
                            "hash": "b" * 64,
                            "data_url": "data:image/jpeg;base64,AA==",
                            "source": {"kind": "desktop-capture", "targetId": tid, "captureMode": "window"},
                        },
                    }
                    obs = obs_fn(target_id=tid, capture="window")
                    self.assertTrue(obs["ok"])
                    # Must NOT strip Mac pointsPerPixel / imageScale metadata!
                    self.assertAlmostEqual(obs["pointsPerPixel"], ppp, places=6)
                    self.assertAlmostEqual(obs["imageScale"], img_scale, places=6)
                    self.assertAlmostEqual(obs["image"]["pointsPerPixel"], ppp, places=6)
                    self.assertAlmostEqual(obs["image"]["imageScale"], img_scale, places=6)

                    # Image-space pixel coords -> Mac window points
                    act_fn(target_id=tid, action="click_at", x=px_in, y=py_in)
                    step = self.mac_mock.act_calls[-1][1]["input_steps"][0]
                    self.assertEqual((step["x"], step["y"]), (exp_x, exp_y))

                    # norm_x / norm_y -> direct Mac window points (NO double scaling!)
                    act_fn(target_id=tid, action="click_at", norm_x=500, norm_y=500)
                    step_n = self.mac_mock.act_calls[-1][1]["input_steps"][0]
                    self.assertEqual((step_n["x"], step_n["y"]), (exp_x, exp_y))

    def test_mac_paste_text_and_verify_input_text_carry_snapshot_version_and_draft_guard(self) -> None:
        tid = "mac:700:202"
        self.mac_mock.windows[tid] = {"title": "ChatClient", "pid": 700, "windowWidth": 1200, "windowHeight": 800}
        act_fn = self.registry.get("desktop_act").fn

        with patch.object(PERM, "authorize", return_value=None):
            # 1. Direct paste_text + draft_only on mac:... keeps paste_text action & passes snapshot_version to verify_input_text
            r1 = act_fn(
                target_id=tid,
                action="paste_text",
                text="第一行\n第二行",
                select_all=True,
                press_enter=True,
                draft_only=True,
                snapshot_version="sv_mac_100",
                element_id="el_input",
            )
            self.assertTrue(r1["ok"] and r1.get("draftOnly"))
            steps1 = self.mac_mock.act_calls[-1][1]["input_steps"]
            self.assertEqual([s["action"] for s in steps1], ["paste_text", "wait_ms", "verify_input_text"])
            self.assertEqual(steps1[0]["text"], "第一行\n第二行")
            self.assertTrue(steps1[0]["select_all"])
            self.assertEqual(steps1[2]["expected"], "第一行\n第二行")
            self.assertEqual(steps1[2]["snapshot_version"], "sv_mac_100")
            self.assertEqual(steps1[2]["element_id"], "el_input")

            # 2. click_at + type_text(input_method="paste") + draft_only on mac:...
            r2 = act_fn(
                target_id=tid,
                action="click_at",
                x=300,
                y=700,
                type_text="多行草稿\n不发送",
                input_method="paste",
                press_enter=True,
                draft_only=True,
                snapshot_version="sv_mac_101",
            )
            self.assertTrue(r2["ok"] and r2.get("draftOnly"))
            steps2 = self.mac_mock.act_calls[-1][1]["input_steps"]
            self.assertEqual([s["action"] for s in steps2], ["click_at", "wait_ms", "paste_text", "wait_ms", "verify_input_text"])
            self.assertEqual(steps2[4]["snapshot_version"], "sv_mac_101")

            # 3. sequence with paste_text + explicit verify_input_text + enter stripped by draft_only
            r3 = act_fn(
                target_id=tid,
                action="sequence",
                draft_only=True,
                snapshot_version="sv_mac_102",
                element_id="el_box",
                input_steps=[
                    {"action": "paste_text", "text": "hello 😊", "verify": True},
                    {"action": "keypress", "key": "enter"},
                ],
            )
            self.assertTrue(r3["ok"] and r3.get("draftOnly"))
            steps3 = self.mac_mock.act_calls[-1][1]["input_steps"]
            self.assertEqual([s["action"] for s in steps3], ["paste_text", "wait_ms", "verify_input_text"])
            self.assertEqual(steps3[2]["snapshot_version"], "sv_mac_102")
            self.assertEqual(steps3[2]["element_id"], "el_box")

            # 4. click_text + type_text + draft_only forwards cleanly
            r4 = act_fn(
                target_id=tid,
                action="click_text",
                text="搜索",
                type_text="关键词",
                press_enter=True,
                draft_only=True,
                snapshot_version="sv_mac_103",
            )
            self.assertTrue(r4["ok"] and r4.get("draftOnly"))
            call4 = self.mac_mock.act_calls[-1][1]
            self.assertEqual(call4["action"], "click_text")
            self.assertFalse(call4["press_enter"])
            self.assertTrue(call4["verify_before_enter"])
            self.assertEqual(call4["snapshot_version"], "sv_mac_103")


class TestM28WindowManagementAndSafety(_B16ToolsTestBase):
    """M2-8: All 6 manage_window actions (Win32 + UIA fallback + RPC + desktop_act) + W22 + close safety gate."""

    @unittest.skipUnless(sys.platform == "win32", "Windows manage_window engine test")
    def test_win32_manage_window_all_six_actions_and_no_snapshot_mutation(self) -> None:
        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        engine._snapshots["sv_keep_1"] = {"hwnd": 9001, "controls": {}}
        snap_seq_before = engine._snap_seq

        state = {"rect": [100, 100, 800, 600], "min": False, "max": False, "open": True}
        win32_calls: list[tuple] = []

        def _fake_set_window_pos(hwnd, _after, x, y, cx, cy, flags):
            win32_calls.append(("SetWindowPos", hwnd, x, y, cx, cy, flags))
            if not (flags & 0x0002):  # not SWP_NOMOVE
                state["rect"][0] = int(x)
                state["rect"][1] = int(y)
            if not (flags & 0x0001):  # not SWP_NOSIZE
                state["rect"][2] = int(cx)
                state["rect"][3] = int(cy)
            return 1

        def _fake_show_window(hwnd, cmd):
            win32_calls.append(("ShowWindow", hwnd, cmd))
            if cmd == 3:
                state["max"] = True
                state["min"] = False
                state["rect"] = [0, 0, 1920, 1080]
            elif cmd == 6:
                state["min"] = True
            elif cmd == 9:
                state["min"] = False
                state["max"] = False
                state["rect"] = [120, 140, 1024, 768]
            return 1

        def _fake_post_message(hwnd, msg, wp, lp):
            win32_calls.append(("PostMessageW", hwnd, msg, wp, lp))
            if msg == 0x0010:  # WM_CLOSE
                state["open"] = False
            return 1

        with patch.object(DH._user32, "IsWindow", side_effect=lambda _h: 1 if state["open"] else 0), \
             patch.object(DH._user32, "IsIconic", side_effect=lambda _h: 1 if state["min"] else 0), \
             patch.object(DH._user32, "IsZoomed", side_effect=lambda _h: 1 if state["max"] else 0), \
             patch.object(DH._user32, "GetForegroundWindow", return_value=9001), \
             patch.object(DH._user32, "GetWindowThreadProcessId", return_value=0), \
             patch.object(DH._user32, "SetWindowPos", side_effect=_fake_set_window_pos), \
             patch.object(DH._user32, "ShowWindow", side_effect=_fake_show_window), \
             patch.object(DH._user32, "PostMessageW", side_effect=_fake_post_message), \
             patch.object(DH, "_window_rect", side_effect=lambda _h: list(state["rect"])), \
             patch.object(DH, "_window_title", return_value="ManagedApp"):
            # 1. move
            r_mv = engine.dispatch({"method": "manage_window", "params": {"hwnd": 9001, "action": "move", "x": 220, "y": 160}})
            self.assertTrue(r_mv["ok"], r_mv)
            self.assertEqual(r_mv["action"], "move")
            self.assertEqual(r_mv["rect"], {"x": 220, "y": 160, "width": 800, "height": 600})

            # 2. resize
            r_rs = engine.dispatch({"method": "manage_window", "params": {"hwnd": 9001, "action": "resize", "width": 1280, "height": 720}})
            self.assertTrue(r_rs["ok"], r_rs)
            self.assertEqual(r_rs["action"], "resize")
            self.assertEqual(r_rs["rect"], {"x": 220, "y": 160, "width": 1280, "height": 720})

            # 3. maximize
            r_mx = engine.manage_window(9001, "maximize")
            self.assertTrue(r_mx["ok"], r_mx)
            self.assertEqual(r_mx["windowState"], "maximized")
            self.assertEqual(r_mx["rect"], {"x": 0, "y": 0, "width": 1920, "height": 1080})

            # 4. minimize
            r_mn = engine.manage_window(9001, "minimize")
            self.assertTrue(r_mn["ok"], r_mn)
            self.assertEqual(r_mn["windowState"], "minimized")

            # 5. restore
            r_rt = engine.manage_window(9001, "restore")
            self.assertTrue(r_rt["ok"], r_rt)
            self.assertTrue(r_rt["wasMinimized"])
            self.assertEqual(r_rt["windowState"], "visible")
            self.assertEqual(r_rt["rect"], {"x": 120, "y": 140, "width": 1024, "height": 768})

            # 6. close
            r_cl = engine.manage_window(9001, "close")
            self.assertTrue(r_cl["ok"], r_cl)
            self.assertEqual(r_cl["action"], "close")
            self.assertTrue(r_cl["closed"])
            self.assertEqual(r_cl["windowState"], "closed")

        # Snapshots MUST NEVER be written or mutated by manage_window!
        self.assertEqual(list(engine._snapshots.keys()), ["sv_keep_1"])
        self.assertEqual(engine._snap_seq, snap_seq_before)
        self.assertIn(("PostMessageW", 9001, 0x0010, 0, 0), win32_calls)

    @unittest.skipUnless(sys.platform == "win32", "Windows UIA fallback test")
    def test_win32_manage_window_uses_uia_fallback_when_setwindowpos_fails(self) -> None:
        engine = DH.DesktopHelperEngine()
        self.addCleanup(engine.close)
        with patch.object(DH._user32, "IsWindow", return_value=1), \
             patch.object(DH._user32, "IsIconic", return_value=0), \
             patch.object(DH._user32, "IsZoomed", return_value=0), \
             patch.object(DH._user32, "GetForegroundWindow", return_value=9002), \
             patch.object(DH._user32, "GetWindowThreadProcessId", return_value=0), \
             patch.object(DH._user32, "SetWindowPos", return_value=0), \
             patch.object(DH, "_window_rect", return_value=[300, 200, 900, 600]), \
             patch.object(DH, "_window_title", return_value="UiaOnlyApp"), \
             patch.object(engine, "_uia_manage_window_fallback", return_value=True) as fb:
            res = engine.manage_window(9002, "move", x=300, y=200)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res.get("fallback"), "uia")
        fb.assert_called_once_with(9002, "move", x=300, y=200)

    def test_w22_builtin_browser_restore_and_manage_return_clean_unsupported(self) -> None:
        cdp = DB.BuiltinBrowserCdpBackend()
        r_rest = cdp.restore_window("tab:abc")
        self.assertFalse(r_rest["ok"])
        self.assertEqual(r_rest["errorCode"], "unsupported_for_builtin_browser")
        r_mv = cdp.manage_window("tab:abc", "move", x=10, y=20)
        self.assertFalse(r_mv["ok"])
        self.assertEqual(r_mv["errorCode"], "unsupported_for_builtin_browser")

    def test_end_to_end_desktop_act_six_window_actions_and_mandatory_close_confirmation(self) -> None:
        self._set_mode("auto")
        tid = "win:9100"
        self.win_mock.windows[tid] = {
            "title": "EditorWindow",
            "appName": "editor.exe",
            "processExe": "C:/Apps/editor.exe",
            "pid": 9100,
            "hwnd": 0x9100,
            "windowCreatedAt": 123456,
            "windowWidth": 1920,
            "windowHeight": 1080,
        }
        act_fn = self.registry.get("desktop_act").fn

        # 1. Verify permissions.rule_review ALWAYS requires human for close / close_window
        for act_name in ("close", "close_window"):
            rev = PERM.rule_review({
                "kind": "desktop-act",
                "tool": "desktop_act",
                "action": act_name,
                "target": tid,
                "isolatedInput": False,
                "highRiskControl": False,
            })
            self.assertEqual(rev["decision"], "human", f"rule_review must return human for {act_name}")

        # 2. First 5 non-destructive actions auto-execute in `auto` mode on non-sensitive window
        r_mv = act_fn(target_id=tid, action="move", x=120, y=80)
        self.assertTrue(r_mv["ok"] and r_mv["action"] == "move")
        self.assertEqual(r_mv["rect"]["x"], 120)
        self.assertEqual(r_mv["rect"]["y"], 80)

        r_mv2 = act_fn(target_id=tid, action="move_window", x=200, y=150)
        self.assertTrue(r_mv2["ok"] and r_mv2["action"] == "move")

        r_rs = act_fn(target_id=tid, action="resize", width=1024, height=768)
        self.assertTrue(r_rs["ok"] and r_rs["action"] == "resize")
        self.assertEqual((r_rs["rect"]["width"], r_rs["rect"]["height"]), (1024, 768))

        r_rs2 = act_fn(target_id=tid, action="resize_window", x=50, y=60, width=1280, height=720)
        self.assertTrue(r_rs2["ok"] and r_rs2["action"] == "resize")

        r_mx = act_fn(target_id=tid, action="maximize")
        self.assertTrue(r_mx["ok"] and r_mx["action"] == "maximize")

        r_mn = act_fn(target_id=tid, action="minimize")
        self.assertTrue(r_mn["ok"] and r_mn["action"] == "minimize")

        r_rt = act_fn(target_id=tid, action="restore")
        self.assertTrue(r_rt["ok"] and r_rt["action"] == "restore")

        r_rt2 = act_fn(target_id=tid, action="restore_window")
        self.assertTrue(r_rt2["ok"] and r_rt2["action"] == "restore")

        self.assertEqual(
            [c[1] for c in self.win_mock.manage_calls],
            ["move", "move", "resize", "resize", "maximize", "minimize", "restore", "restore"],
        )

        # 3. CRITICAL SAFETY: `close` in `auto` mode MUST prompt human (never auto-execute)!
        before_cnt = len(self.win_mock.manage_calls)
        row_deny, res_deny, err_deny = self._run_expecting_pending(
            lambda: act_fn(target_id=tid, action="close"),
            expected_kind="desktop-act",
            decision="deny",
            action_id="act_close_deny",
        )
        self.assertIsNone(res_deny)
        self.assertIsNotNone(err_deny)
        self.assertEqual(getattr(err_deny, "code", ""), "approval_denied")
        self.assertTrue((row_deny.get("action") or {}).get("highRiskControl"))
        self.assertEqual(len(self.win_mock.manage_calls), before_cnt, "Denied close must NOT invoke backend")

        # 4. CRITICAL SAFETY: `close_window` in `auto` mode ALSO prompts human, and approving executes close
        row_ok, res_ok, err_ok = self._run_expecting_pending(
            lambda: act_fn(target_id=tid, action="close_window"),
            expected_kind="desktop-act",
            decision="allow",
            action_id="act_close_allow",
        )
        self.assertIsNone(err_ok)
        self.assertIsInstance(res_ok, dict)
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["action"], "close")
        self.assertEqual(self.win_mock.manage_calls[-1][1], "close")

        # 5. Even in `full` mode, `close` MUST still prompt human!
        self._set_mode("full")
        before_full = len(self.win_mock.manage_calls)
        _, _, err_full = self._run_expecting_pending(
            lambda: act_fn(target_id=tid, action="close"),
            expected_kind="desktop-act",
            decision="deny",
            action_id="act_close_full_deny",
        )
        self.assertIsNotNone(err_full)
        self.assertEqual(getattr(err_full, "code", ""), "approval_denied")
        self.assertEqual(len(self.win_mock.manage_calls), before_full)


if __name__ == "__main__":
    unittest.main()
