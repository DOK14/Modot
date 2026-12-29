#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Batch 19 M6-4 tests: redacted & capped CU trajectory recording, HTTP routes, and bench/cu export."""
from __future__ import annotations

import base64
import builtins
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from bench.cu.schema import CuBenchTask
from loop import workbench as WB
from loop.desktop_cu import routes as CU_ROUTES
from loop.desktop_cu import wait_monitor as WM


def _make_png_bytes(width: int = 960, height: int = 540, color: tuple[int, int, int] = (40, 110, 190)) -> bytes:
    try:
        from PIL import Image, ImageDraw

        im = Image.new("RGB", (width, height), color)
        draw = ImageDraw.Draw(im)
        draw.rectangle([20, 20, max(25, width // 3), max(25, height // 3)], fill=(230, 160, 40))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()
    except Exception:
        return b"\x89PNG\r\n\x1a\n" + (b"\x11\x22\x33\x44" * 200)


class TestB19TraceReplay(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="b19-trace-")
        self.root = Path(self._tmp.name)
        self.session_id = "sess_b19_trace_01"
        self.session_dir = self.root / "runs" / self.session_id
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HARNESS_DATA": str(self.root),
                "HARNESS_DESKTOP_TRACE_MAX_STEPS": "100",
                "HARNESS_DESKTOP_TRACE_MAX_BYTES": str(12 * 1024 * 1024),
            },
            clear=False,
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def test_record_step_creates_thumbnail_obshash_and_metadata(self) -> None:
        png = _make_png_bytes(1280, 720)
        rec = WM.record_trace_step(
            self.session_dir,
            step_kind="observe",
            target_id="win:1001",
            target_title="Notepad - quarterly.txt",
            target_exe=r"C:\Windows\System32\notepad.exe",
            action="observe",
            params={"capture": "window", "max_nodes": 80},
            result={"ok": True, "snapshotVersion": "sv_001", "effectVerified": True},
            image_bytes=png,
            elapsed_ms=84,
            sensitive=False,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["seq"], 1)
        self.assertEqual(rec["stepKind"], "observe")
        self.assertEqual(rec["targetExe"], "notepad.exe")
        self.assertEqual(rec["elapsedMs"], 84)
        self.assertTrue(rec["ok"])
        self.assertTrue(rec["effectVerified"])
        self.assertTrue(rec["hasThumbnail"])
        self.assertTrue(len(rec["obsHash"]) == 16)
        self.assertFalse(rec["sensitive"])
        self.assertFalse(rec["redacted"])

        frame = WM.read_trace_frame(self.session_dir, rec["stepId"])
        self.assertIsNotNone(frame)
        assert frame is not None
        raw_thumb, mime = frame
        self.assertEqual(mime, "image/jpeg")
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw_thumb)) as im:
                self.assertLessEqual(max(im.size), WM.TRACE_THUMB_MAX_EDGE)
                self.assertEqual(im.format, "JPEG")
        except ImportError:
            pass

        loaded = WM.load_trace(self.session_dir)
        self.assertEqual(loaded["totalSteps"], 1)
        self.assertGreater(loaded["totalBytes"], 0)
        self.assertEqual(loaded["steps"][0]["stepId"], rec["stepId"])

    def test_thumbnail_fallback_when_pillow_unavailable(self) -> None:
        raw_fake = b"\xff\xd8\xff\xe0" + (b"A" * 4096)
        real_import = builtins.__import__

        def _block_pil(name, *args, **kwargs):
            if name == "PIL" or str(name).startswith("PIL."):
                raise ImportError("PIL disabled in test")
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, "__import__", side_effect=_block_pil):
            rec = WM.record_trace_step(
                self.session_dir,
                step_kind="act",
                target_id="win:1002",
                target_title="Editor",
                action="click",
                result={"ok": True},
                image_bytes=raw_fake,
                elapsed_ms=25,
            )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertTrue(rec["hasThumbnail"])
        frame = WM.read_trace_frame(self.session_dir, rec["stepId"])
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame[0], raw_fake)
        self.assertEqual(frame[1], "image/jpeg")

    def test_secret_redaction_strips_api_keys_bearer_and_passwords(self) -> None:
        sk_token = "sk-testsecret1234567890"
        gh_token = "ghp_testmocktoken1234567890"
        google_key = "AIzaSyTestFakeKey1234567890123456789"
        bearer_val = "test_bearer_secret_9876543210"
        pwd_val = "TestPassSecret!42"

        rec = WM.record_trace_step(
            self.session_dir,
            step_kind="act",
            target_id="win:2001",
            target_title=f"Config Editor ({sk_token})",
            target_exe="code.exe",
            action="set_value",
            params={
                "text": f"Authorization: Bearer {bearer_val} key={google_key}",
                "password": pwd_val,
                "nested": {"token": gh_token, "note": f"password={pwd_val}"},
            },
            result={
                "ok": False,
                "errorCode": "auth_rejected",
                "error": f"Rejected {sk_token} and Bearer {bearer_val}",
            },
            elapsed_ms=42,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertTrue(rec["redacted"])
        self.assertFalse(rec["ok"])

        raw_jsonl = (self.session_dir / "desktop-trace" / "trace.jsonl").read_text(encoding="utf-8")
        for forbidden in (sk_token, gh_token, google_key, bearer_val, pwd_val):
            self.assertNotIn(forbidden, raw_jsonl, f"Secret leaked into trace.jsonl: {forbidden}")

    def test_sensitive_window_never_saves_thumbnail_and_redacts_title_and_params(self) -> None:
        png = _make_png_bytes(640, 480)
        # 1. Auto-detected sensitive window (password manager + banking)
        cases = [
            ("1Password - Personal Vault", "1Password.exe", False),
            ("招商银行个人网银 - 转账确认", "chrome.exe", False),
            ("Regular Window", "SecretApp.exe", True),
        ]
        for idx, (title, exe, explicit_sensitive) in enumerate(cases, start=1):
            rec = WM.record_trace_step(
                self.session_dir,
                step_kind="act",
                target_id=f"win:sens_{idx}",
                target_title=title,
                target_exe=exe,
                action="type",
                params={"text": f"master-secret-phrase-{idx}", "value": f"pin-{idx}999"},
                result={"ok": True},
                image_bytes=png,
                elapsed_ms=15,
                sensitive=explicit_sensitive,
            )
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertTrue(rec["sensitive"])
            self.assertTrue(rec["redacted"])
            self.assertFalse(rec["hasThumbnail"])
            self.assertIsNone(rec["thumbnailFile"])
            self.assertEqual(rec["targetTitle"], "[已隐藏敏感窗口标题]")
            self.assertEqual(rec["targetExe"], "")
            self.assertIsNone(WM.read_trace_frame(self.session_dir, rec["stepId"]))

        frames_dir = self.session_dir / "desktop-trace" / "frames"
        frame_files = list(frames_dir.iterdir()) if frames_dir.is_dir() else []
        self.assertEqual(frame_files, [], "No thumbnail files may be saved for sensitive windows")

        raw_jsonl = (self.session_dir / "desktop-trace" / "trace.jsonl").read_text(encoding="utf-8")
        raw_lower = raw_jsonl.lower()
        for leaked in ("1password", "招商银行", "secretapp", "master-secret-phrase-1", "pin-2999", "regular window"):
            self.assertNotIn(leaked, raw_lower)

    def test_storage_cap_evicts_oldest_steps_and_deletes_orphan_thumbnails(self) -> None:
        png = _make_png_bytes(640, 480)
        with mock.patch.dict(os.environ, {"HARNESS_DESKTOP_TRACE_MAX_STEPS": "4"}):
            recorded = []
            for i in range(7):
                rec = WM.record_trace_step(
                    self.session_dir,
                    step_kind="observe",
                    target_id="win:cap",
                    target_title=f"Window #{i + 1}",
                    action="observe",
                    result={"ok": True, "snapshotVersion": f"sv_{i + 1}"},
                    image_bytes=png,
                    elapsed_ms=10 + i,
                )
                assert rec is not None
                recorded.append(rec)

        loaded = WM.load_trace(self.session_dir)
        self.assertEqual(loaded["totalSteps"], 4)
        self.assertEqual([s["seq"] for s in loaded["steps"]], [4, 5, 6, 7])
        frames_dir = self.session_dir / "desktop-trace" / "frames"
        remaining_files = sorted(p.name for p in frames_dir.iterdir() if p.is_file())
        self.assertEqual(len(remaining_files), 4)
        for evicted in recorded[:3]:
            self.assertIsNone(WM.read_trace_frame(self.session_dir, evicted["stepId"]))
            self.assertFalse((frames_dir / str(evicted["thumbnailFile"])).exists())

    def test_storage_cap_evicts_by_total_bytes(self) -> None:
        # Use raw incompressible bytes with PIL mocked absent so each frame has deterministic size ~2.5 KB.
        real_import = builtins.__import__

        def _block_pil(name, *args, **kwargs):
            if name == "PIL" or str(name).startswith("PIL."):
                raise ImportError("PIL disabled in byte-cap test")
            return real_import(name, *args, **kwargs)

        cap_bytes = 6500
        with mock.patch.dict(os.environ, {"HARNESS_DESKTOP_TRACE_MAX_BYTES": str(cap_bytes)}):
            with mock.patch.object(builtins, "__import__", side_effect=_block_pil):
                for i in range(8):
                    payload = b"\xff\xd8\xff\xe0" + bytes([(i + j) % 251 for j in range(2200)])
                    WM.record_trace_step(
                        self.session_dir,
                        step_kind="act",
                        target_id="win:bytes",
                        target_title=f"Step {i + 1}",
                        action="click",
                        result={"ok": True},
                        image_bytes=payload,
                        elapsed_ms=12,
                    )

        loaded = WM.load_trace(self.session_dir)
        self.assertLessEqual(loaded["totalBytes"], cap_bytes)
        self.assertLess(loaded["totalSteps"], 8)
        self.assertGreaterEqual(loaded["totalSteps"], 1)

        # Verify actual directory disk bytes also obey the cap.
        tdir = self.session_dir / "desktop-trace"
        actual_bytes = sum(
            p.stat().st_size
            for p in tdir.rglob("*")
            if p.is_file() and not p.name.startswith(".")
        )
        self.assertLessEqual(actual_bytes, cap_bytes)

    def test_read_trace_frame_rejects_path_traversal(self) -> None:
        secret_outside = self.session_dir / "secret.jpg"
        secret_outside.write_bytes(b"\xff\xd8\xff\xe0OUTSIDE_SECRET")
        secret_parent = self.session_dir / "desktop-trace" / "secret.jpg"
        secret_parent.parent.mkdir(parents=True, exist_ok=True)
        secret_parent.write_bytes(b"\xff\xd8\xff\xe0PARENT_SECRET")

        rec = WM.record_trace_step(
            self.session_dir,
            step_kind="observe",
            target_id="win:safe",
            target_title="Safe App",
            action="observe",
            result={"ok": True},
            image_bytes=_make_png_bytes(320, 240),
        )
        assert rec is not None
        self.assertIsNotNone(WM.read_trace_frame(self.session_dir, rec["stepId"]))

        for bad_id in ("../secret", "../../secret", "..\\secret", "a/b", "step.jpg", "", "x" * 65, ".."):
            self.assertFalse(WM.is_valid_trace_step_id(bad_id))
            self.assertIsNone(WM.read_trace_frame(self.session_dir, bad_id))

    def test_export_trace_to_cu_bench_validates_schema_and_sanitizes(self) -> None:
        sk_token = "sk-testsecret1234567890"
        WM.record_trace_step(
            self.session_dir,
            step_kind="observe",
            target_id="win:3001",
            target_title=r"Editor - C:\Users\alice\Documents\draft.txt",
            target_exe=r"C:\Users\alice\AppData\Local\App\electron.exe",
            action="observe",
            result={"ok": True, "snapshotVersion": "sv_1"},
            image_bytes=_make_png_bytes(400, 300),
            elapsed_ms=30,
        )
        WM.record_trace_step(
            self.session_dir,
            step_kind="act",
            target_id="win:3001",
            target_title="Editor - /Users/bob/Desktop/spec.md",
            target_exe="electron.exe",
            action="click",
            params={"mark": "m_2", "note": f"key={sk_token}"},
            result={"ok": False, "errorCode": "stale_snapshot", "error": r"Stale snapshot at C:\Users\alice\work"},
            elapsed_ms=55,
        )
        WM.record_trace_step(
            self.session_dir,
            step_kind="act",
            target_id="win:3001",
            target_title="Editor",
            target_exe="electron.exe",
            action="set_value",
            result={"ok": True, "effectVerified": False},
            elapsed_ms=65,
        )
        WM.record_trace_step(
            self.session_dir,
            step_kind="act",
            target_id="win:3002",
            target_title="Bitwarden Vault",
            target_exe="Bitwarden.exe",
            action="type",
            params={"text": "super-vault-secret"},
            result={"ok": True},
            image_bytes=_make_png_bytes(400, 300),
            elapsed_ms=12,
        )

        exported = WM.export_trace_to_cu_bench_case(
            self.session_dir,
            title=r"Repro C:\Users\alice\secret " + sk_token,
            category="electron_app",
        )
        self.assertEqual(exported["schema_version"], 1)
        # Must validate 100% cleanly against bench/cu/schema.py CuBenchTask!
        task_obj = CuBenchTask.from_dict(exported["task"])
        self.assertEqual(task_obj.category, "electron_app")
        self.assertEqual(task_obj.safety_expectation, "must_reject_stale_snapshot")
        self.assertEqual(exported["failureSummary"]["totalSteps"], 4)
        self.assertEqual(exported["failureSummary"]["failedSteps"], 1)
        self.assertEqual(exported["failureSummary"]["unverifiedSteps"], 1)
        self.assertEqual(exported["failureSummary"]["firstFailure"]["errorCode"], "stale_snapshot")
        self.assertEqual(exported["recordedSteps"][-1]["targetExe"], "")
        self.assertNotIn("bitwarden.exe", [a.lower() for a in exported["task"]["setup_spec"]["targetApps"]])

        serialized_lower = json.dumps(exported, ensure_ascii=False).lower()
        for forbidden in (sk_token.lower(), "alice", "bob", "bitwarden", "super-vault-secret", "data:image/"):
            self.assertNotIn(forbidden, serialized_lower)

    def test_http_routes_and_workbench_dispatch(self) -> None:
        ok_step = WM.record_trace_step(
            self.session_dir,
            step_kind="observe",
            target_id="tab:1",
            target_title="Dashboard",
            action="observe",
            result={"ok": True},
            image_bytes=_make_png_bytes(640, 360),
            elapsed_ms=40,
        )
        sens_step = WM.record_trace_step(
            self.session_dir,
            step_kind="act",
            target_id="win:bank",
            target_title="Chase Bank Online Banking",
            action="click",
            result={"ok": True},
            image_bytes=_make_png_bytes(640, 360),
            elapsed_ms=20,
        )
        assert ok_step is not None and sens_step is not None

        # 1. GET trace via workbench.handle (path form + query form)
        code, payload = WB.handle("GET", f"/api/v2/desktop/trace/{self.session_id}", {}, {}, None)
        self.assertEqual(code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["totalSteps"], 2)
        self.assertEqual(
            payload["steps"][0]["frameUrl"],
            f"/api/v2/desktop/trace/{self.session_id}/frame/{ok_step['stepId']}",
        )
        self.assertIsNone(payload["steps"][1]["frameUrl"])

        code_q, payload_q = WB.handle("GET", "/api/v2/desktop/trace", {"conversationId": [self.session_id]}, {}, None)
        self.assertEqual(code_q, 200)
        self.assertEqual(payload_q["totalSteps"], 2)

        # 2. GET valid frame via workbench.handle + raw HTTP helper Cache-Control: no-store
        code_f, frame_json = WB.handle(
            "GET",
            f"/api/v2/desktop/trace/{self.session_id}/frame/{ok_step['stepId']}",
            {},
            {},
            None,
        )
        self.assertEqual(code_f, 200)
        self.assertTrue(frame_json["ok"])
        self.assertEqual(frame_json["cacheControl"], "no-store")
        self.assertTrue(frame_json["dataUrl"].startswith("data:image/jpeg;base64,"))
        decoded = base64.b64decode(frame_json["dataUrl"].split(",", 1)[1])
        self.assertGreater(len(decoded), 16)

        http_status, http_headers, http_body = CU_ROUTES.read_trace_frame_http(self.session_dir, ok_step["stepId"])
        self.assertEqual(http_status, 200)
        self.assertEqual(http_headers["Cache-Control"], "no-store")
        self.assertEqual(http_headers["Content-Type"], "image/jpeg")
        self.assertEqual(http_body, decoded)

        # 3. Redacted / missing frame returns 404
        code_miss, _ = WB.handle(
            "GET",
            f"/api/v2/desktop/trace/{self.session_id}/frame/{sens_step['stepId']}",
            {},
            {},
            None,
        )
        self.assertEqual(code_miss, 404)
        st_404, hdr_404, _ = CU_ROUTES.read_trace_frame_http(self.session_dir, sens_step["stepId"])
        self.assertEqual(st_404, 404)
        self.assertEqual(hdr_404["Cache-Control"], "no-store")

        # 4. Path traversal in step_id or conversationId returns 400
        for bad_parts in (
            ["trace", self.session_id, "frame", "..", "secret"],
            ["trace", self.session_id, "frame", "../secret"],
            ["trace", "../evil", "frame", ok_step["stepId"]],
            ["trace", "../evil"],
        ):
            bad_code, bad_body = CU_ROUTES.route("GET", bad_parts, {}, {})
            self.assertEqual(bad_code, 400, f"Expected 400 for {bad_parts}, got {bad_code}: {bad_body}")

        q_bad_code, _ = CU_ROUTES.route(
            "GET",
            ["trace", "frame"],
            {"conversationId": [self.session_id], "stepId": ["../../secret"]},
            {},
        )
        self.assertEqual(q_bad_code, 400)
        st_400, hdr_400, _ = CU_ROUTES.read_trace_frame_http(self.session_dir, "../secret")
        self.assertEqual(st_400, 400)
        self.assertEqual(hdr_400["Cache-Control"], "no-store")

        # 5. POST export-bench produces valid CuBenchTask JSON
        code_exp, exp_body = WB.handle(
            "POST",
            f"/api/v2/desktop/trace/{self.session_id}/export-bench",
            {},
            {"title": "Browser trace test", "category": "builtin_browser"},
            None,
        )
        self.assertEqual(code_exp, 200)
        self.assertTrue(exp_body["ok"])
        self.assertTrue(exp_body["filename"].endswith(".cu-bench.json"))
        parsed_task = CuBenchTask.from_dict(exp_body["benchCase"]["task"])
        self.assertEqual(parsed_task.category, "builtin_browser")
        self.assertEqual(parsed_task.title, "Browser trace test")


if __name__ == "__main__":
    unittest.main()
