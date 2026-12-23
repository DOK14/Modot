#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Modot CLI Hub v1.1.10 Computer Use 2.5（Neuro 快循环 × Skydive 宏链）自动化回归测试。

覆盖核心场景：
1. `zoom_norm` 贴边防裁切与整窗真实 0–1000 网格刻度保留；
2. Skydive 风格 `compute_diff_crop` 与 `desktop_act(observe_after="diff")`：无变化 0 图返回、有变化仅裁剪局部 ROI 省 70%+ 面积；
3. `draft_only=True` 全链路强护栏（覆盖 `click_text` 与 `sequence`/`input_steps` 中强制剥离回车并保留粘贴校验）；
4. 零工具数膨胀动作别名统一（`paste_text`、`context_menu`、`scroll_until`→`scroll_read`、`from_norm`/`to_norm`）；
5. Skydive 无侵入屏幕引导标注 `action="annotate"`（不抢键鼠、不触碰 `desktop-host-input`、支持 `duration_ms=0` 清除）；
6. MCP Schema 零膨胀对等性（仍保持 6 个桌面工具，新参数全部对外部 CLI 透出）。
"""
from __future__ import annotations

import base64
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image, ImageDraw


def _make_png_data_url(width: int, height: int, bg: tuple[int, int, int], rect: tuple[int, int, int, int, tuple[int, int, int]] | None = None) -> str:
    im = Image.new("RGB", (width, height), bg)
    if rect is not None:
        x0, y0, x1, y1, col = rect
        ImageDraw.Draw(im).rectangle([x0, y0, x1, y1], fill=col)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class _FakeHostBackend:
    name = "host_desktop"
    isolated_input = False

    def __init__(self, frames: list[str] | None = None) -> None:
        self.frames = list(frames or [_make_png_data_url(1000, 800, (24, 24, 28))])
        self.frame_idx = 0
        self.observe_calls: list[dict] = []
        self.act_calls: list[dict] = []
        self.focus_calls: list[tuple[str, dict]] = []

    def available(self) -> bool:
        return True

    def owns_target(self, target_id: str) -> bool:
        return target_id.startswith("win:")

    def capture_monitor_frame(self, target_id: str, *, max_width: int = 1280) -> dict:
        idx = min(self.frame_idx, len(self.frames) - 1)
        self.frame_idx += 1
        return {"ok": True, "data_url": self.frames[idx], "width": 1000, "height": 800}

    def observe(self, target_id: str, **kwargs) -> dict:
        self.observe_calls.append(dict(kwargs))
        crop = kwargs.get("crop_bounds")
        w, h = (crop[2], crop[3]) if isinstance(crop, list) and len(crop) == 4 else (1000, 800)
        out = {
            "ok": True,
            "title": "WeChat",
            "windowState": "visible",
            "bounds": [0, 0, 1000, 800],
            "snapshotVersion": "snap-1",
        }
        if kwargs.get("capture") in {"region", "window"}:
            out["image"] = {"data_url": _make_png_data_url(max(60, w), max(60, h), (30, 32, 36)), "width": w, "height": h}
        return out

    def act(self, target_id: str, **kwargs) -> dict:
        self.act_calls.append(dict(kwargs))
        return {"ok": True, "status": "acted", "title": "WeChat", "windowBounds": {"x": 0, "y": 0, "w": 1000, "h": 800}}

    def focus(self, target_id: str, payload: dict) -> dict:
        self.focus_calls.append((target_id, dict(payload)))
        return {"ok": True, "overlayVisibility": "visible" if not payload.get("clear") else "cleared"}


class TestV1110ComputerUse25(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="modot-cu25-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _install_tools(self, fake_backend: _FakeHostBackend):
        from loop import desktop_backend as DB
        from loop import desktop_tools as DT
        from loop import permissions as PERM
        from loop.session import Session
        from loop.tools import Registry

        sess = Session(self.tmp)
        reg = Registry()
        DT.install(sess, self.tmp, reg)
        auth_calls: list[dict] = []

        def _fake_auth(req, **_kw):
            auth_calls.append(dict(req))
            return True

        p1 = mock.patch.object(DB, "resolve_backend", return_value=fake_backend)
        p2 = mock.patch.object(PERM, "authorize", side_effect=_fake_auth)
        return reg, auth_calls, p1, p2

    def test_01_zoom_norm_edge_clamp_and_global_grid_labels(self) -> None:
        """zoom_norm 贴边自动防缩水，且 desktop_observe 自动开启 2x 放大并保留原整窗 0-1000 网格刻度。"""
        from loop import desktop_tools as DT

        crop, nb = DT.resolve_zoom_crop_bounds([980, 960], 1000, 800)
        self.assertEqual(crop[0], 720)
        self.assertEqual(crop[2], 280)
        self.assertEqual(crop[1], 576)
        self.assertEqual(crop[3], 224)
        self.assertAlmostEqual(nb[0], 720.0, places=1)
        self.assertAlmostEqual(nb[2], 1000.0, places=1)

        fake = _FakeHostBackend()
        reg, _, p1, p2 = self._install_tools(fake)
        with p1, p2:
            res = reg.get("desktop_observe").fn(target_id="win:0x100", zoom_norm=[950, 900], coordinate_grid=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["zoomRegion"]["cropBounds"], [720, 576, 280, 224])
        self.assertEqual(res["coordinateGrid"]["normBounds"], [720, 720, 1000, 1000])
        self.assertEqual(fake.observe_calls[-1]["capture"], "region")
        self.assertEqual(fake.observe_calls[-1]["zoom_scale"], 2.0)

    def test_02_skydive_diff_crop_zero_image_on_noop_and_compact_roi_on_change(self) -> None:
        """Skydive 风格 observe_after='diff'：无变化零图返回；局部弹窗变化仅裁切 ROI 并节省 >75% 图像面积。"""
        from loop import desktop_tools as DT

        base_img = _make_png_data_url(1000, 800, (20, 22, 26))
        changed_img = _make_png_data_url(1000, 800, (20, 22, 26), rect=(740, 620, 860, 680, (240, 90, 40)))

        noop = DT.compute_diff_crop(base_img, base_img)
        self.assertTrue(noop["ok"])
        self.assertFalse(noop["changed"])
        self.assertIsNone(noop["data_url"])
        self.assertEqual(noop["savedAreaPercent"], 100.0)

        diff = DT.compute_diff_crop(base_img, changed_img, coordinate_grid=True)
        self.assertTrue(diff["ok"])
        self.assertTrue(diff["changed"])
        self.assertGreater(diff["savedAreaPercent"], 75.0)
        self.assertTrue(str(diff["data_url"]).startswith("data:image/png;base64,"))
        self.assertLessEqual(diff["diffNormBounds"][0], 740)
        self.assertGreaterEqual(diff["diffNormBounds"][2], 860)

        # 通过 desktop_act(observe_after="diff") 端到端验证无变化不传图、有变化传局部裁剪图
        fake_noop = _FakeHostBackend(frames=[base_img, base_img])
        reg1, _, p1, p2 = self._install_tools(fake_noop)
        with p1, p2:
            r_noop = reg1.get("desktop_act").fn(target_id="win:0x101", action="click", norm_x=500, norm_y=500, observe_after="diff")
        self.assertTrue(r_noop["ok"])
        self.assertFalse(r_noop["diffObservation"]["changed"])
        self.assertNotIn("image", r_noop)

        fake_chg = _FakeHostBackend(frames=[base_img, changed_img])
        reg2, _, p3, p4 = self._install_tools(fake_chg)
        with p3, p4:
            r_chg = reg2.get("desktop_act").fn(target_id="win:0x101", action="click", norm_x=800, norm_y=650, observe_after="diff")
        self.assertTrue(r_chg["ok"])
        self.assertTrue(r_chg["diffObservation"]["changed"])
        self.assertTrue(r_chg["image"]["diffCropped"])
        self.assertGreater(r_chg["diffObservation"]["savedAreaPercent"], 75.0)

    def test_03_draft_only_blocks_enter_on_visual_and_sequence_actions(self) -> None:
        """draft_only=True 必须对 click_text 和 sequence/input_steps 同步拦截回车并保留粘贴读回核对。"""
        fake = _FakeHostBackend()
        reg, _, p1, p2 = self._install_tools(fake)
        with p1, p2:
            r1 = reg.get("desktop_act").fn(
                target_id="win:0x102",
                action="click_text",
                text="输入",
                type_text="测试草稿，不发回车",
                press_enter=True,
                draft_only=True,
            )
            r2 = reg.get("desktop_act").fn(
                target_id="win:0x102",
                action="sequence",
                draft_only=True,
                input_steps=[
                    {"action": "click", "norm_x": 500, "norm_y": 900},
                    {"action": "paste_text", "text": "宏链草稿，逗号后不丢字", "verify": True},
                    {"action": "keypress", "key": "enter"},
                ],
            )
        self.assertTrue(r1["ok"] and r1.get("draftOnly"))
        c1 = fake.act_calls[0]
        self.assertFalse(c1["press_enter"])
        self.assertTrue(c1["verify_before_enter"])

        self.assertTrue(r2["ok"] and r2.get("draftOnly"))
        steps2 = fake.act_calls[1]["input_steps"]
        self.assertEqual([s["action"] for s in steps2], ["click", "paste_text", "wait_ms", "verify_input_text"])
        self.assertEqual((steps2[0]["x"], steps2[0]["y"]), (500, 720))

    def test_04_unified_aliases_paste_context_menu_scroll_until_and_drag_norm(self) -> None:
        """统一动作别名：paste_text / context_menu / scroll_until->scroll_read / drag from_norm->from_xy。"""
        fake = _FakeHostBackend()
        reg, _, p1, p2 = self._install_tools(fake)
        with p1, p2:
            reg.get("desktop_act").fn(target_id="win:0x103", action="paste_text", text="中文逗号，不吃字")
            reg.get("desktop_act").fn(target_id="win:0x103", action="context_menu", norm_x=400, norm_y=500, menu_item="撤回")
            reg.get("desktop_act").fn(target_id="win:0x103", action="scroll_until", direction="up", stop_text="10:30", pages=5)
            reg.get("desktop_act").fn(target_id="win:0x103", action="drag", from_norm=[200, 250], to_norm=[700, 750])

        self.assertEqual(fake.act_calls[0]["action"], "type_text")
        self.assertEqual(fake.act_calls[0]["input_method"], "paste")

        cm_steps = fake.act_calls[1]["input_steps"]
        self.assertEqual([s["action"] for s in cm_steps], ["right_click", "click_menu_item"])
        self.assertEqual(cm_steps[1]["text"], "撤回")

        self.assertEqual(fake.act_calls[2]["action"], "scroll_read")
        self.assertEqual(fake.act_calls[2]["stop_text"], "10:30")

        drag_step = fake.act_calls[3]["input_steps"][0]
        self.assertEqual(drag_step["action"], "drag")
        self.assertEqual(drag_step["from"], [200, 200])
        self.assertEqual(drag_step["to"], [700, 600])

    def test_05_skydive_zero_touch_annotate_guide_mode(self) -> None:
        """action='annotate' 零键鼠侵占：只申请 desktop-read，绘制高亮框+引导标签，duration_ms=0 可清除。"""
        fake = _FakeHostBackend()
        reg, auth_calls, p1, p2 = self._install_tools(fake)
        with p1, p2:
            r_show = reg.get("desktop_act").fn(
                target_id="win:0x104",
                action="annotate",
                norm_x=600,
                norm_y=400,
                highlight_label="点击这里开启硬件加速",
                duration_ms=9000,
            )
            r_clr = reg.get("desktop_act").fn(target_id="win:0x104", action="annotate", duration_ms=0)

        self.assertTrue(r_show["ok"])
        self.assertEqual(r_show["status"], "annotated")
        self.assertFalse(r_show["inputOccupied"])
        self.assertTrue(r_show["isolatedInput"])
        self.assertEqual(r_show["pointerXY"], [600, 320])
        self.assertEqual(auth_calls[0]["kind"], "desktop-read")
        self.assertEqual(len(fake.act_calls), 0)
        self.assertEqual(fake.focus_calls[0][1]["label"], "点击这里开启硬件加速")
        self.assertAlmostEqual(fake.focus_calls[0][1]["ttlSec"], 9.0, places=1)

        self.assertTrue(r_clr["ok"] and r_clr["cleared"])
        self.assertTrue(fake.focus_calls[1][1].get("clear"))

    def test_06_mcp_schema_parity_and_zero_tool_count_bloat(self) -> None:
        """MCP 桌面工具严格保持 6 个不膨胀，且向外部 CLI 完整透出 Computer Use 2.5 参数。"""
        from loop import modot_mcp_server as MCP

        tools = MCP.enabled_tools(["desktop"])
        names = [t["name"] for t in tools]
        self.assertEqual(len(names), 6)
        by_name = {t["name"]: t for t in tools}

        obs_props = by_name["desktop_observe"]["inputSchema"]["properties"]
        self.assertIn("zoom_norm", obs_props)
        self.assertIn("coordinate_grid", obs_props)

        act_props = by_name["desktop_act"]["inputSchema"]["properties"]
        self.assertIn("diff", act_props["observe_after"]["enum"])
        for key in ("from_norm", "to_norm", "duration_ms", "anchor_text", "occurrence", "exact", "draft_only"):
            self.assertIn(key, act_props)

    def test_07_skydive_assert_changed_macro_circuit_breaker(self) -> None:
        """desktop_helper.act_input 的 assert_changed 断言：画面无变化立即熔断后续步骤，有变化则放行。"""
        from loop import desktop_helper as DH

        if not DH.IS_WINDOWS:
            self.skipTest("Windows only")

        def _png_bytes(col: tuple[int, int, int]) -> bytes:
            im = Image.new("RGB", (200, 160), col)
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()

        f_same = _png_bytes((18, 20, 24))
        f_diff = _png_bytes((220, 90, 40))

        eng = DH.DesktopHelperEngine()
        try:
            # 1) 画面毫无变化 -> assert_changed 熔断，后续 wait_ms/steps 绝不执行
            with mock.patch.object(DH._user32, "IsWindow", return_value=1), \
                 mock.patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
                 mock.patch.object(DH, "_is_process_elevated", return_value=False), \
                 mock.patch.object(DH, "_window_rect", return_value=(0, 0, 200, 160)), \
                 mock.patch.object(DH._user32, "SendInput", return_value=1), \
                 mock.patch.object(eng, "_capture_single_window_png", side_effect=lambda *a, **kw: {"ok": True, "_orig_png": f_same, "frameHash": "0" * 16}):
                r_fail = eng.act_input(
                    hwnd=12345,
                    steps=[
                        {"action": "click", "x": 50, "y": 50},
                        {"action": "assert_changed", "timeout_ms": 120},
                        {"action": "wait_ms", "ms": 10},
                    ],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                    cooperative=False,
                )
            self.assertFalse(r_fail["ok"])
            self.assertEqual(r_fail.get("errorCode"), "assertion_failed")
            self.assertEqual(r_fail.get("completedStepIndex"), 1)

            # 2) 画面发生变化 -> assert_changed 放行并完成全部 3 步
            seq_frames = [f_same, f_same, f_diff]
            idx_box = [0]

            def _next_frame(*_a, **_kw):
                i = min(idx_box[0], len(seq_frames) - 1)
                idx_box[0] += 1
                png = seq_frames[i]
                return {"ok": True, "_orig_png": png, "frameHash": ("0" * 16 if png is f_same else "f" * 16)}

            with mock.patch.object(DH._user32, "IsWindow", return_value=1), \
                 mock.patch.object(DH._user32, "GetWindowThreadProcessId", return_value=1), \
                 mock.patch.object(DH, "_is_process_elevated", return_value=False), \
                 mock.patch.object(DH, "_window_rect", return_value=(0, 0, 200, 160)), \
                 mock.patch.object(DH._user32, "SendInput", return_value=1), \
                 mock.patch.object(eng, "_capture_single_window_png", side_effect=_next_frame):
                r_ok = eng.act_input(
                    hwnd=12345,
                    steps=[
                        {"action": "click", "x": 50, "y": 50},
                        {"action": "assert_changed", "timeout_ms": 200},
                        {"action": "wait_ms", "ms": 10},
                    ],
                    check_active_user_input=False,
                    enable_physical_brake=False,
                    cooperative=False,
                )
            self.assertTrue(r_ok["ok"], r_ok)
            self.assertEqual(r_ok.get("assertionsPassed"), 1)
        finally:
            eng.close()


if __name__ == "__main__":
    unittest.main()
