"""Comprehensive offline tests + live Windows SAPI smoke for loop/voice_stt.py."""
from __future__ import annotations

import array, base64, hashlib, io, json, math, os, struct, sys, tarfile, tempfile, threading, time, unittest, wave, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import voice_stt as vstt


def _make_wav(
    duration_sec: float = 0.6,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
    sampwidth: int = 2,
    amplitude: float = 0.4,
    freq_hz: float = 440.0,
) -> bytes:
    nframes = max(1, int(round(duration_sec * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        raw = bytearray()
        for i in range(nframes):
            s = amplitude * math.sin(2.0 * math.pi * freq_hz * i / sample_rate)
            for _ in range(channels):
                if sampwidth == 1:
                    raw.append(max(0, min(255, int(round(s * 127.0 + 128.0)))))
                elif sampwidth == 2:
                    raw.extend(struct.pack("<h", max(-32768, min(32767, int(round(s * 32767.0))))))
                elif sampwidth == 3:
                    val = max(-8388608, min(8388607, int(round(s * 8388607.0))))
                    if val < 0:
                        val += 0x1000000
                    raw.extend((val & 0xFF, (val >> 8) & 0xFF, (val >> 16) & 0xFF))
                elif sampwidth == 4:
                    raw.extend(struct.pack("<i", max(-2147483648, min(2147483647, int(round(s * 2147483647.0))))))
        wf.writeframes(bytes(raw))
    return buf.getvalue()


class _MockHttpServer:
    """Flexible local HTTP mock server for STT endpoints and mirror downloads."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _dispatch(self, method: str):
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length) if length else b""
                rec = {
                    "method": method,
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                }
                outer.requests.append(rec)
                status, resp_headers, resp_body = outer.handler_fn(rec)
                self.send_response(status)
                for hk, hv in (resp_headers or {}).items():
                    self.send_header(hk, hv)
                if isinstance(resp_body, bytes):
                    self.send_header("Content-Length", str(len(resp_body)))
                    self.end_headers()
                    self.wfile.write(resp_body)
                else:
                    self.end_headers()
                    for chunk in resp_body:
                        self.wfile.write(chunk)
                        self.wfile.flush()

            def do_GET(self):
                self._dispatch("GET")

            def do_POST(self):
                self._dispatch("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class VoiceSttLocalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="modot-voice-local-")
        self.addCleanup(self.temp.cleanup)
        self.data_root = Path(self.temp.name).resolve()
        vstt.clear_unsupported_endpoint_cache()
        self.addCleanup(vstt.clear_unsupported_endpoint_cache)
        self.addCleanup(vstt._SHERPA_WORKER.shutdown)
        self.addCleanup(vstt._SAPI_WORKER.shutdown)

        clean_env = {
            "HARNESS_DATA": str(self.data_root),
            "HARNESS_MODELS": str(self.data_root / "models.json"),
            "HARNESS_CREDS": str(self.data_root / "credentials.env"),
            "HARNESS_STT_BASE_URL": "",
            "HARNESS_STT_API_KEY": "",
            "HARNESS_STT_MODEL": "",
            "HARNESS_STT_MIRROR_URL": "",
            "HARNESS_STT_MODEL_DIR": "",
            "HARNESS_STT_OS_NATIVE": "0",
            "HARNESS_LOCAL_STT_CMD": "",
            "HARNESS_BASE_URL": "",
            "HARNESS_API_KEY": "",
            "HARNESS_MODEL": "",
        }
        self._env_patch = patch.dict(os.environ, clean_env, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    # ── 1. Audio Decoder & PCM Gate ─────────────────────────────────────────

    def test_decode_wav_variants_and_metrics(self):
        for sr, ch, sw in [(16000, 1, 2), (48000, 2, 2), (44100, 2, 2), (16000, 1, 1), (24000, 1, 3), (32000, 2, 4)]:
            wav_in = _make_wav(0.5, sample_rate=sr, channels=ch, sampwidth=sw, amplitude=0.35)
            wav_out, metrics = vstt.decode_audio_to_wav16k(wav_in, "audio/wav")
            self.assertEqual(wav_out[:4], b"RIFF")
            self.assertEqual(metrics["sampleRate"], 16000)
            self.assertEqual(metrics["channels"], 1)
            self.assertGreaterEqual(metrics["durationMs"], 470)
            self.assertLessEqual(metrics["durationMs"], 530)
            self.assertGreater(metrics["peak"], 5000)
            self.assertGreater(metrics["rms"], 2000.0)

    def test_pyav_frame_extraction_all_formats_without_numpy(self):
        import av  # bundled in pipeline python

        for fmt, layout, sr in [("fltp", "stereo", 48000), ("flt", "mono", 48000), ("s16p", "stereo", 16000), ("s16", "mono", 16000), ("s32p", "mono", 16000), ("u8p", "mono", 16000), ("u8", "stereo", 16000)]:
            frame = av.AudioFrame(format=fmt, layout=layout, samples=480)
            frame.sample_rate = sr
            if fmt == "fltp":
                samples = array.array("f", [0.5 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(480)]).tobytes()
                frame.planes[0].update(samples)
                frame.planes[1].update(samples)
            elif fmt == "flt":
                frame.planes[0].update(array.array("f", [0.5 * math.sin(2.0 * math.pi * 440.0 * i / sr) for i in range(480)]).tobytes())
            elif fmt == "s16p":
                samples = array.array("h", [int(15000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(480)]).tobytes()
                frame.planes[0].update(samples)
                frame.planes[1].update(samples)
            elif fmt == "s16":
                frame.planes[0].update(array.array("h", [int(15000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(480)]).tobytes())
            elif fmt == "s32p":
                frame.planes[0].update(array.array("i", [int(900000000 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(480)]).tobytes())
            elif fmt == "u8p":
                frame.planes[0].update(bytes(128 + int(80 * math.sin(2.0 * math.pi * 440.0 * i / sr)) for i in range(480)))
            elif fmt == "u8":
                raw = bytearray()
                for i in range(480):
                    v = 128 + int(80 * math.sin(2.0 * math.pi * 440.0 * i / sr))
                    raw.extend((v, v))
                frame.planes[0].update(bytes(raw))

            mono = vstt._frame_to_mono_floats(frame)
            self.assertEqual(len(mono), 480)
            self.assertGreater(max(abs(x) for x in mono), 0.3)

        # Verify _decode_with_pyav end-to-end with mocked av.open yielding real 48kHz stereo fltp frames
        frames = []
        for idx in range(50):  # 50 * 480 = 24000 samples @ 48kHz = 0.5s
            f = av.AudioFrame(format="fltp", layout="stereo", samples=480)
            f.sample_rate = 48000
            raw = array.array("f", [0.4 * math.sin(2.0 * math.pi * 440.0 * (idx * 480 + i) / 48000) for i in range(480)]).tobytes()
            f.planes[0].update(raw)
            f.planes[1].update(raw)
            frames.append(f)

        class _FakeStream:
            type = "audio"
            rate = 48000

        class _FakeContainer:
            streams = [_FakeStream()]
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def decode(self, stream): return iter(frames)

        with patch("av.open", return_value=_FakeContainer()):
            wav_out, metrics = vstt.decode_audio_to_wav16k(b"\x1a\x45\xdf\xa3" + b"\x00" * 64, "audio/webm;codecs=opus")
        self.assertEqual(wav_out[:4], b"RIFF")
        self.assertEqual(metrics["durationMs"], 500)
        self.assertGreater(metrics["peak"], 5000)

    def test_audio_gates_short_silent_corrupt_empty_large(self):
        # Too short (< 250ms)
        short_wav = _make_wav(0.12, amplitude=0.5)
        code, body = vstt.transcribe_audio(short_wav, "audio/wav", self.data_root)
        self.assertEqual(code, 400)
        self.assertEqual(body["code"], "recording_too_short")
        self.assertEqual(body["errorCode"], "recording_too_short")
        self.assertLess(body["audioMetrics"]["durationMs"], 250)

        # Digital silence
        silent_wav = _make_wav(0.6, amplitude=0.0)
        code, body = vstt.transcribe_audio(silent_wav, "audio/wav", self.data_root)
        self.assertEqual(code, 400)
        self.assertEqual(body["code"], "mic_silent")
        self.assertEqual(body["audioMetrics"]["peak"], 0)

        # Near-silence below floor
        quiet_wav = _make_wav(0.6, amplitude=0.0002)
        code, body = vstt.transcribe_audio(quiet_wav, "audio/wav", self.data_root)
        self.assertEqual(code, 400)
        self.assertEqual(body["code"], "mic_silent")

        # Corrupted WebM (>= 44 bytes)
        code, body = vstt.transcribe_audio(b"\x1a\x45\xdf\xa3" + b"\xff" * 128, "audio/webm;codecs=opus", self.data_root)
        self.assertEqual(code, 400)
        self.assertEqual(body["code"], "audio_decode_failed")

        # Empty & oversized
        code_e, body_e = vstt.transcribe_audio(b"", "audio/wav", self.data_root)
        self.assertEqual(code_e, 400)
        self.assertEqual(body_e["code"], "empty_audio")
        code_l, body_l = vstt.transcribe_audio(b"a" * 2048, "audio/wav", self.data_root, max_bytes=1024)
        self.assertEqual(code_l, 413)
        self.assertEqual(body_l["code"], "audio_too_large")

    def test_sanitize_language_and_mime_helpers(self):
        self.assertEqual(vstt.sanitize_voice_language("zh-CN"), "zh-CN")
        self.assertEqual(vstt.sanitize_voice_language("auto"), "")
        self.assertEqual(vstt.sanitize_voice_language("--inject"), "")
        self.assertEqual(vstt.voice_mime_to_ext("audio/webm;codecs=opus"), ("audio/webm", ".webm"))
        self.assertEqual(vstt.voice_mime_to_ext("audio/mp4"), ("audio/mp4", ".m4a"))
        self.assertEqual(vstt.voice_mime_to_ext("unknown/x"), ("audio/webm", ".webm"))

    # ── 2. Settings Persistence & Secret Non-Leakage ────────────────────────

    def test_settings_save_validation_and_secret_masking(self):
        secret = "test-voice-api-key-placeholder-9876543210"
        res = vstt.save_voice_settings(
            self.data_root,
            {"mode": "custom", "baseUrl": "https://example.invalid/v1/", "apiKey": secret, "model": "whisper-1", "mirrorUrl": "https://mirror.example.invalid/stt/"},
        )
        self.assertTrue(res["ok"])
        dumped = json.dumps(res, ensure_ascii=False)
        self.assertNotIn(secret, dumped)
        self.assertTrue(res["status"]["custom"]["hasApiKey"])
        self.assertTrue(res["status"]["settings"]["hasApiKey"])
        self.assertEqual(res["status"]["settings"]["baseUrl"], "https://example.invalid/v1")

        # Empty apiKey preserves existing key
        res2 = vstt.save_voice_settings(self.data_root, {"model": "gpt-4o-mini-transcribe", "apiKey": ""})
        self.assertTrue(res2["ok"])
        self.assertTrue(res2["status"]["settings"]["hasApiKey"])
        self.assertNotIn(secret, json.dumps(res2, ensure_ascii=False))

        # clearApiKey removes key
        res3 = vstt.save_voice_settings(self.data_root, {"clearApiKey": True})
        self.assertTrue(res3["ok"])
        self.assertFalse(res3["status"]["settings"]["hasApiKey"])

        # Validation rejects bad mode / non-http scheme
        bad_mode = vstt.save_voice_settings(self.data_root, {"mode": "invalid_mode"})
        self.assertFalse(bad_mode["ok"])
        self.assertEqual(bad_mode["httpStatus"], 400)
        bad_url = vstt.save_voice_settings(self.data_root, {"baseUrl": "file:///etc/passwd"})
        self.assertFalse(bad_url["ok"])
        self.assertEqual(bad_url["httpStatus"], 400)

    # ── 3. Tier 1 Custom STT & Error Classification / Redaction ─────────────

    def test_tier1_error_classification_and_secret_redaction(self):
        wav = _make_wav(0.5, amplitude=0.4)
        secret = "test-stt-secret-placeholder-0123456789"
        for status_code, expected_err_code in [(401, "stt_auth_failed"), (429, "stt_rate_limited"), (404, "stt_unsupported_endpoint"), (500, "stt_upstream_error")]:
            with _MockHttpServer(lambda req, sc=status_code: (sc, {"Content-Type": "text/plain"}, f"upstream err {secret}".encode("utf-8"))) as srv:
                with patch.dict(os.environ, {"HARNESS_STT_BASE_URL": f"{srv.origin}/v1", "HARNESS_STT_API_KEY": secret}):
                    code, body = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
            self.assertEqual(code, 502)
            self.assertEqual(body["code"], expected_err_code)
            self.assertNotIn(secret, json.dumps(body, ensure_ascii=False))

    # ── 4. Tier 2 Provider Mapping, Gemini Native & Unsupported Cache ───────

    def test_tier2_provider_mapping_matrix(self):
        sf = vstt._classify_provider_for_stt("https://api.siliconflow.cn/v1", "Qwen/Qwen2.5-72B")
        self.assertEqual((sf["providerId"], sf["sttModel"], sf["supported"]), ("siliconflow", "FunAudioLLM/SenseVoiceSmall", True))

        zp = vstt._classify_provider_for_stt("https://open.bigmodel.cn/api/paas/v4", "glm-4.5")
        self.assertEqual((zp["providerId"], zp["sttModel"], zp["requiresWav"]), ("zhipu", "glm-asr-2512", True))

        gq = vstt._classify_provider_for_stt("https://api.groq.com/openai/v1", "llama-3.3-70b")
        self.assertEqual((gq["providerId"], gq["sttModel"]), ("groq", "whisper-large-v3-turbo"))

        oa = vstt._classify_provider_for_stt("https://api.openai.com/v1", "gpt-5")
        self.assertEqual((oa["providerId"], oa["sttModel"], oa["fallbackModel"]), ("openai", "gpt-4o-mini-transcribe", "whisper-1"))

        gm = vstt._classify_provider_for_stt("https://generativelanguage.googleapis.com/v1beta/openai", "gemini-2.5-pro")
        self.assertEqual((gm["protocol"], gm["sttModel"], gm["requiresWav"]), ("gemini_inline", "gemini-2.5-pro", True))

        for unsup_url in ("https://api.deepseek.com/v1", "https://api.moonshot.cn/v1", "https://api.anthropic.com/v1"):
            res = vstt._classify_provider_for_stt(unsup_url, "chat-model")
            self.assertFalse(res["supported"])

    def test_tier2_scans_secondary_profiles_and_caches_404_in_0ms(self):
        wav = _make_wav(0.5, amplitude=0.4)
        # Mock server returns 404 on first profile, 200 on second call path
        def handler(req):
            if req["path"].startswith("/bad/"):
                return 404, {"Content-Type": "application/json"}, b'{"error":"not found"}'
            return 200, {"Content-Type": "application/json"}, json.dumps({"text": "备用端点识别成功"}, ensure_ascii=False).encode("utf-8")

        with _MockHttpServer(handler) as srv:
            (self.data_root / "models.json").write_text(
                json.dumps({
                    "version": 1,
                    "main": "p-ds",
                    "profiles": [
                        {"id": "p-ds", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1", "api_key": "test-ds-key-0123456789", "model": "deepseek-chat"},
                        {"id": "p-bad", "name": "NoStt", "base_url": f"{srv.origin}/bad", "api_key": "test-bad-key-0123456789", "model": "llm-only"},
                        {"id": "p-good", "name": "GoodStt", "base_url": f"{srv.origin}/good", "api_key": "test-good-key-0123456789", "model": "asr-model"},
                    ],
                }),
                encoding="utf-8",
            )
            # First call: DeepSeek skipped 0ms -> /bad gets 404 & cached -> /good succeeds!
            code1, body1 = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
            self.assertEqual(code1, 200)
            self.assertEqual(body1["text"], "备用端点识别成功")
            self.assertEqual([r["path"] for r in srv.requests], ["/bad/audio/transcriptions", "/good/audio/transcriptions"])

            # Second call: /bad is cached unsupported -> 0ms skip straight to /good!
            code2, body2 = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
            self.assertEqual(code2, 200)
            self.assertEqual(len(srv.requests), 3)
            self.assertEqual(srv.requests[2]["path"], "/good/audio/transcriptions")

    def test_tier2_openai_fallback_and_gemini_native_inline(self):
        wav = _make_wav(0.5, amplitude=0.4)
        # 1) OpenAI gpt-4o-mini-transcribe -> 404 -> fallback to whisper-1
        seen_models: list[str] = []
        def oa_handler(req):
            txt = req["body"].decode("latin1")
            if "gpt-4o-mini-transcribe" in txt:
                seen_models.append("gpt-4o-mini-transcribe")
                return 404, {"Content-Type": "application/json"}, b'{"error":"model not found"}'
            seen_models.append("whisper-1")
            return 200, {"Content-Type": "application/json"}, json.dumps({"text": "OpenAI 回退成功"}, ensure_ascii=False).encode("utf-8")

        with _MockHttpServer(oa_handler) as srv:
            fake_prov = {
                "profileId": "p-oa", "profileName": "OpenAI", "providerId": "openai",
                "protocol": "openai_transcriptions", "sttModel": "gpt-4o-mini-transcribe",
                "fallbackModel": "whisper-1", "engine": "provider_openai", "engineLabel": "OpenAI",
                "baseUrl": f"{srv.origin}/v1", "apiKey": "test-oa-key-0123456789",
                "requiresWav": False, "supported": True, "cachedUnsupported": False,
            }
            with patch.object(vstt, "_discover_tier2_providers", return_value=[fake_prov]):
                code, body = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(code, 200)
        self.assertEqual(body["text"], "OpenAI 回退成功")
        self.assertEqual(body["model"], "whisper-1")
        self.assertEqual(seen_models, ["gpt-4o-mini-transcribe", "whisper-1"])

        # 2) Gemini native generateContent with inlineData audio/wav base64
        gem_payloads: list[dict] = []
        def gem_handler(req):
            gem_payloads.append({"path": req["path"], "key": req["headers"].get("x-goog-api-key"), "json": json.loads(req["body"].decode("utf-8"))})
            return 200, {"Content-Type": "application/json"}, json.dumps({"candidates": [{"content": {"parts": [{"text": "Gemini 原生音频识别"}]}}]}, ensure_ascii=False).encode("utf-8")

        with _MockHttpServer(gem_handler) as srv:
            gem_prov = {
                "profileId": "p-gem", "profileName": "Gemini", "providerId": "gemini",
                "protocol": "gemini_inline", "sttModel": "gemini-2.5-flash", "fallbackModel": "",
                "engine": "provider_gemini", "engineLabel": "Google Gemini",
                "baseUrl": f"{srv.origin}/v1beta/openai", "apiKey": "test-gem-key-placeholder-0123",
                "requiresWav": True, "supported": True, "cachedUnsupported": False,
            }
            with patch.object(vstt, "_discover_tier2_providers", return_value=[gem_prov]):
                code, body = vstt.transcribe_audio(wav, "audio/wav", self.data_root, language="zh")
        self.assertEqual(code, 200)
        self.assertEqual(body["text"], "Gemini 原生音频识别")
        self.assertEqual(body["provider"], "gemini")
        self.assertEqual(gem_payloads[0]["path"], "/v1beta/models/gemini-2.5-flash:generateContent")
        self.assertEqual(gem_payloads[0]["key"], "test-gem-key-placeholder-0123")
        inline = gem_payloads[0]["json"]["contents"][0]["parts"][1]["inlineData"]
        self.assertEqual(inline["mimeType"], "audio/wav")
        self.assertEqual(base64.b64decode(inline["data"])[:4], b"RIFF")

    # ── 5. Tier 3 Safe Archive Extraction, Download Manager & Warm Worker ───

    def test_safe_archive_extraction_rejects_traversal_abs_symlinks_and_bombs(self):
        # ZIP: path traversal
        z_trav = self.data_root / "trav.zip"
        with zipfile.ZipFile(z_trav, "w") as zf:
            zf.writestr("../escape.txt", "evil")
        with self.assertRaises(ValueError):
            vstt.safe_extract_zip(z_trav, self.data_root / "out1")

        # ZIP: absolute path
        z_abs = self.data_root / "abs.zip"
        with zipfile.ZipFile(z_abs, "w") as zf:
            zf.writestr("/etc/evil.txt", "evil")
        with self.assertRaises(ValueError):
            vstt.safe_extract_zip(z_abs, self.data_root / "out2")

        # ZIP: symlink
        z_sym = self.data_root / "sym.zip"
        with zipfile.ZipFile(z_sym, "w") as zf:
            zi = zipfile.ZipInfo("link.txt")
            zi.external_attr = (0o120777 << 16)
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(ValueError):
            vstt.safe_extract_zip(z_sym, self.data_root / "out3")

        # ZIP: bomb limit
        z_bomb = self.data_root / "bomb.zip"
        with zipfile.ZipFile(z_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("big.bin", b"0" * 4096)
        with self.assertRaises(ValueError):
            vstt.safe_extract_zip(z_bomb, self.data_root / "out4", max_bytes=1024)

        # TAR: traversal & symlink
        t_trav = self.data_root / "trav.tar"
        with tarfile.open(t_trav, "w") as tf:
            ti = tarfile.TarInfo("sub/../../escape.txt")
            data = b"evil"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        with self.assertRaises(ValueError):
            vstt.safe_extract_tar(t_trav, self.data_root / "out5")

        t_sym = self.data_root / "sym.tar"
        with tarfile.open(t_sym, "w") as tf:
            ti = tarfile.TarInfo("symlink")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        with self.assertRaises(ValueError):
            vstt.safe_extract_tar(t_sym, self.data_root / "out6")

        # Valid zip & tar extract cleanly
        z_ok = self.data_root / "ok.zip"
        with zipfile.ZipFile(z_ok, "w") as zf:
            zf.writestr("pkg/hello.txt", "world")
        out_ok = self.data_root / "out_ok"
        vstt.safe_extract_zip(z_ok, out_ok)
        self.assertEqual((out_ok / "pkg" / "hello.txt").read_text(encoding="utf-8"), "world")

    def _build_fake_wheel_bytes(self, files: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for nm, content in files.items():
                zf.writestr(nm, content)
        return buf.getvalue()

    def test_download_manager_mirror_fallback_sha256_cancel_and_delete(self):
        core_whl = self._build_fake_wheel_bytes({"sherpa_onnx/lib/onnxruntime.dll": b"fake-ort-dll"})
        bind_whl = self._build_fake_wheel_bytes({
            "sherpa_onnx/__init__.py": b"__version__ = '2.0.4'\n",
            "sherpa_onnx/lib/_sherpa_onnx.cp313-win_amd64.pyd": b"fake-pyd",
        })
        onnx_bytes = b"\x08\x07ONNX_FAKE_MODEL_" + b"M" * 4096
        tok_bytes = b"<unk> 0\n<s> 1\n</s> 2\n" + b"a 3\n" * 20

        core_sha = hashlib.sha256(core_whl).hexdigest()
        bind_sha = hashlib.sha256(bind_whl).hexdigest()
        onnx_sha = hashlib.sha256(onnx_bytes).hexdigest()
        tok_sha = hashlib.sha256(tok_bytes).hexdigest()

        files_map = {
            "/m2/core.whl": core_whl,
            "/m2/bind.whl": bind_whl,
            "/m2/model.int8.onnx": onnx_bytes,
            "/m2/tokens.txt": tok_bytes,
        }
        def mirror_handler(req):
            if req["path"].startswith("/m1/"):
                return 503, {"Content-Type": "text/plain"}, b"mirror 1 down"
            if req["path"] in files_map:
                return 200, {"Content-Type": "application/octet-stream"}, files_map[req["path"]]
            return 404, {}, b""

        with _MockHttpServer(mirror_handler) as srv:
            fake_rt_targets = [
                {"name": "core.whl", "size": len(core_whl), "sha256": core_sha, "mirrors": [("m1", f"{srv.origin}/m1/core.whl"), ("m2", f"{srv.origin}/m2/core.whl")]},
                {"name": "bind.whl", "size": len(bind_whl), "sha256": bind_sha, "mirrors": [("m1", f"{srv.origin}/m1/bind.whl"), ("m2", f"{srv.origin}/m2/bind.whl")]},
            ]
            fake_model_spec = (
                {"filename": "model.int8.onnx", "size": len(onnx_bytes), "sha256": onnx_sha, "mirrors": (("m1", f"{srv.origin}/m1/model.int8.onnx"), ("m2", f"{srv.origin}/m2/model.int8.onnx"))},
                {"filename": "tokens.txt", "size": len(tok_bytes), "sha256": tok_sha, "mirrors": (("m1", f"{srv.origin}/m1/tokens.txt"), ("m2", f"{srv.origin}/m2/tokens.txt"))},
            )
            with patch.object(vstt, "_runtime_download_targets", return_value=fake_rt_targets), patch.object(vstt, "MODEL_FILES_SPEC", fake_model_spec):
                started = vstt.start_local_model_download(self.data_root)
                self.assertTrue(started["ok"])
                self.assertTrue(started["started"])
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st = vstt.get_voice_status(self.data_root)
                    if st["localModel"]["status"] in ("installed", "error"):
                        break
                    time.sleep(0.05)

        st = vstt.get_voice_status(self.data_root)
        self.assertEqual(st["localModel"]["status"], "installed", st["localModel"])
        self.assertTrue(st["localModel"]["installed"])
        self.assertEqual(st["localModel"]["progress"], 100)
        self.assertEqual(st["activeTier"], "local_neural")

        # Idempotent re-download returns alreadyInstalled
        again = vstt.start_local_model_download(self.data_root)
        self.assertTrue(again["alreadyInstalled"])
        self.assertFalse(again["started"])

        # Delete removes model + runtime
        deleted = vstt.delete_local_model(self.data_root)
        self.assertTrue(deleted["ok"])
        self.assertTrue(deleted["deleted"])
        self.assertFalse(deleted["localModel"]["installed"])

        # SHA-256 mismatch fails cleanly without installing
        with _MockHttpServer(mirror_handler) as srv:
            bad_rt = [{"name": "core.whl", "size": len(core_whl), "sha256": "0" * 64, "mirrors": [("m2", f"{srv.origin}/m2/core.whl")]}]
            with patch.object(vstt, "_runtime_download_targets", return_value=bad_rt):
                vstt.start_local_model_download(self.data_root)
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    st = vstt.get_voice_status(self.data_root)
                    if st["localModel"]["status"] in ("installed", "error"):
                        break
                    time.sleep(0.05)
        self.assertEqual(st["localModel"]["status"], "error")
        self.assertIn("SHA-256", st["localModel"]["error"])
        self.assertFalse(st["localModel"]["installed"])

        # Cancellation mid-stream + 409 local_model_downloading
        release_evt = threading.Event()
        def slow_handler(req):
            def gen():
                yield b"X" * 1024
                release_evt.wait(timeout=5.0)
                yield b"Y" * 1024
            return 200, {"Content-Type": "application/octet-stream"}, gen()

        with _MockHttpServer(slow_handler) as srv:
            slow_rt = [{"name": "core.whl", "size": 2048, "sha256": "", "mirrors": [("slow", f"{srv.origin}/slow")]}]
            with patch.object(vstt, "_runtime_download_targets", return_value=slow_rt):
                vstt.start_local_model_download(self.data_root)
                time.sleep(0.15)
                # Explicit local_neural while downloading -> 409 local_model_downloading
                code_409, body_409 = vstt.transcribe_audio(_make_wav(0.5), "audio/wav", self.data_root, mode_override="local_neural")
                self.assertEqual(code_409, 409)
                self.assertEqual(body_409["code"], "local_model_downloading")
                release_evt.set()
                cancelled = vstt.cancel_local_model_download(self.data_root)
        self.assertTrue(cancelled["ok"])
        self.assertFalse(cancelled["localModel"]["installed"])

    def test_tier3_warm_python_worker_and_cli_fallback(self):
        stt_root = self.data_root / "models" / "stt"
        model_dir = stt_root / "sense-voice-int8"
        rt_dir = stt_root / "runtime"
        (rt_dir / "sherpa_onnx" / "lib").mkdir(parents=True, exist_ok=True)
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "model.int8.onnx").write_bytes(b"FAKE_ONNX" * 256)
        (model_dir / "tokens.txt").write_text("<unk> 0\nhello 1\n", encoding="utf-8")
        (rt_dir / "sherpa_onnx" / "lib" / "_sherpa_onnx.pyd").write_bytes(b"fake")
        (rt_dir / "sherpa_onnx" / "__init__.py").write_text(
            "import os\n"
            "class _Res:\n"
            "  def __init__(self, text, lang): self.text = text; self.lang = lang\n"
            "class _Stream:\n"
            "  def __init__(self): self.n = 0; self.result = None\n"
            "  def accept_waveform(self, sr, samples): self.n = len(samples)\n"
            "class OfflineRecognizer:\n"
            "  @classmethod\n"
            "  def from_sense_voice(cls, **kw): return cls()\n"
            "  def create_stream(self): return _Stream()\n"
            "  def decode_stream(self, st): st.result = _Res(f'<|zh|><|NEUTRAL|><|Speech|>本机识别 pid={os.getpid()} n={st.n}', 'zh')\n",
            encoding="utf-8",
        )

        wav = _make_wav(0.5, amplitude=0.4)
        c1, b1 = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(c1, 200, b1)
        self.assertEqual(b1["engine"], "local_sensevoice")
        self.assertEqual(b1["accuracyTier"], "high")
        self.assertNotIn("<|zh|>", b1["text"])
        self.assertIn("本机识别 pid=", b1["text"])

        # Second call reuses the SAME warm subprocess PID!
        c2, b2 = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(c2, 200)
        self.assertEqual(b1["text"], b2["text"])

        # Kill worker mid-flight -> auto-restarts cleanly on next call with new PID!
        if vstt._SHERPA_WORKER._proc is not None:
            vstt._SHERPA_WORKER._proc.kill()
            vstt._SHERPA_WORKER._proc.wait(timeout=3)
        c3, b3 = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(c3, 200)
        self.assertNotEqual(b1["text"], b3["text"])
        self.assertIn("本机识别 pid=", b3["text"])

        # CLI output parser test
        parsed = vstt._parse_sherpa_cli_output('info line\n{"text": "<|en|><|NEUTRAL|>Hello SenseVoice"}\n', "")
        self.assertEqual(parsed, "Hello SenseVoice")

    # ── 6. Tier 4 OS Native Fallback + Live Windows SAPI Smoke ──────────────

    def test_tier4_os_native_disabled_and_macos_unavailable_on_win(self):
        wav = _make_wav(0.5, amplitude=0.4)
        code, body = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(code, 503)
        self.assertEqual(body["code"], "stt_provider_not_configured")
        self.assertTrue(body.get("canDownloadLocalModel"))

        if sys.platform != "darwin":
            c_mac, b_mac = vstt._transcribe_macos_native(wav, self.data_root, language="zh", audio_metrics={"durationMs": 500, "rms": 1000.0, "peak": 8000, "sampleRate": 16000, "channels": 1})
            self.assertEqual(c_mac, 503)
            self.assertEqual(b_mac["code"], "stt_provider_not_configured")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only live SAPI smoke test")
    def test_tier4_live_windows_sapi_day0_fallback_smoke(self):
        wav = _make_wav(0.6, amplitude=0.35)
        with patch.dict(os.environ, {"HARNESS_STT_OS_NATIVE": "1"}):
            os_info = vstt._detect_os_native(self.data_root)
            if not os_info.get("available"):
                self.skipTest("No Windows SAPI speech recognizer installed on host")
            code, body = vstt.transcribe_audio(wav, "audio/wav", self.data_root)
        self.assertEqual(code, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["engine"], "os_native_sapi")
        self.assertEqual(body["accuracyTier"], "basic")
        self.assertEqual(body["provider"], "os_native")
        self.assertTrue((body.get("fallbackNotice") or {}).get("canDownloadLocalModel"))


if __name__ == "__main__":
    unittest.main()
