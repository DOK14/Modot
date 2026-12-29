"""Backend API tests for Batch 18 M7-1 (Voice Dictation STT) and M7-2 (First-Run Onboarding)."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from bin import server as sv
from loop import permissions as PERM


def _http_request(
    method: str,
    url: str,
    *,
    token: str = "",
    body: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict]:
    req_headers: dict[str, str] = dict(headers or {})
    if token:
        req_headers["X-Harness-Token"] = token
    data: bytes | None
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    else:
        data = body
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return int(resp.status), json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except ValueError:
            parsed = {"raw": raw}
        return int(err.code), parsed


class _MockSttServer:
    """Local mock OpenAI-compatible /v1/audio/transcriptions endpoint."""

    def __init__(self, *, transcript: str = "", status: int = 200, error_body: str = ""):
        self.transcript = transcript
        self.status = status
        self.error_body = error_body
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b""
                outer.requests.append({
                    "path": self.path,
                    "authorization": self.headers.get("Authorization") or "",
                    "content_type": self.headers.get("Content-Type") or "",
                    "body_len": len(raw),
                    "body_sample": raw[:4096],
                })
                if outer.status != 200:
                    payload = outer.error_body.encode("utf-8")
                    self.send_response(outer.status)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                payload = json.dumps(
                    {"text": outer.transcript, "language": "zh"},
                    ensure_ascii=False,
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)


class VoiceAndOnboardingApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="modot-b18-api-")
        self.addCleanup(self.temp.cleanup)
        self.data_root = Path(self.temp.name).resolve()

        self._orig_env = dict(os.environ)
        self._orig_root = sv.ROOT
        self._orig_token = sv.TOKEN

        clean_env = {
            "HARNESS_DATA": str(self.data_root),
            "HARNESS_MODELS": str(self.data_root / "models.json"),
            "HARNESS_CREDS": str(self.data_root / "credentials.env"),
            "HARNESS_STT_BASE_URL": "",
            "HARNESS_STT_API_KEY": "",
            "HARNESS_STT_MODEL": "",
            "HARNESS_LOCAL_STT_CMD": "",
            "HARNESS_BASE_URL": "",
            "HARNESS_API_KEY": "",
            "HARNESS_MODEL": "",
        }
        self._env_patch = patch.dict(os.environ, clean_env, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        sv._bind_data_dir(self.data_root)
        self.token = "test-b18-token-9876543210"
        sv.TOKEN = self.token

        self.httpd = sv.WorkbenchHTTPServer(("127.0.0.1", 0), sv.H)
        self.port = int(self.httpd.server_address[1])
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=3)
        sv.TOKEN = self._orig_token
        sv._bind_data_dir(self._orig_root)

    # ── M7-1: Voice Dictation /api/v2/voice/transcribe ────────────────────

    def test_voice_transcribe_requires_auth(self):
        payload = {"audioBase64": base64.b64encode(b"RIFFdemo").decode("ascii"), "mimeType": "audio/wav"}
        code, body = _http_request("POST", f"{self.base_url}/api/v2/voice/transcribe", body=payload)
        self.assertEqual(code, 401)
        self.assertTrue(body.get("auth"))

    def test_voice_transcribe_unconfigured_degrades_with_503(self):
        payload = {"audioBase64": base64.b64encode(b"RIFFdemo").decode("ascii"), "mimeType": "audio/wav"}
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/voice/transcribe",
            token=self.token,
            body=payload,
        )
        self.assertEqual(code, 503)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("errorCode"), "stt_provider_not_configured")
        self.assertEqual(body.get("code"), "stt_provider_not_configured")
        self.assertTrue(body.get("error"))
        self.assertTrue(body.get("errorEn"))

    def test_voice_transcribe_configured_provider_mock_http_mixed_zh_en(self):
        expected_text = "请检查 bin/server.py 和 README.md 里的 auth 校验"
        fake_key = "test-stt-key-placeholder-0123456789"
        with _MockSttServer(transcript=expected_text) as mock_stt:
            with patch.dict(
                os.environ,
                {
                    "HARNESS_STT_BASE_URL": mock_stt.base_url,
                    "HARNESS_STT_API_KEY": fake_key,
                    "HARNESS_STT_MODEL": "whisper-1",
                },
            ):
                audio = b"\x1a\x45\xdf\xa3mock-webm-audio"
                code, body = _http_request(
                    "POST",
                    f"{self.base_url}/api/v2/voice/transcribe",
                    token=self.token,
                    body={
                        "audioBase64": base64.b64encode(audio).decode("ascii"),
                        "mimeType": "audio/webm;codecs=opus",
                        "language": "zh",
                    },
                )
        self.assertEqual(code, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("text"), expected_text)
        self.assertEqual(body.get("provider"), "openai_compatible")
        self.assertEqual(body.get("model"), "whisper-1")
        self.assertEqual(len(mock_stt.requests), 1)
        self.assertEqual(mock_stt.requests[0]["path"], "/v1/audio/transcriptions")
        self.assertEqual(mock_stt.requests[0]["authorization"], f"Bearer {fake_key}")
        self.assertIn(b"mock-webm-audio", mock_stt.requests[0]["body_sample"])

    def test_voice_transcribe_redacts_secret_on_upstream_error(self):
        fake_key = "test-secret-key-placeholder-9876543210"
        with _MockSttServer(status=500, error_body=f"upstream failed for key {fake_key}") as mock_stt:
            with patch.dict(
                os.environ,
                {
                    "HARNESS_STT_BASE_URL": mock_stt.base_url,
                    "HARNESS_STT_API_KEY": fake_key,
                },
            ):
                code, body = _http_request(
                    "POST",
                    f"{self.base_url}/api/v2/voice/transcribe",
                    token=self.token,
                    body={
                        "audioBase64": base64.b64encode(b"audio-bytes").decode("ascii"),
                        "mimeType": "audio/webm",
                    },
                )
        self.assertEqual(code, 502)
        self.assertNotIn(fake_key, json.dumps(body, ensure_ascii=False))

    def test_voice_transcribe_reuses_main_model_provider(self):
        expected_text = "复用默认模型端点转写 server.py"
        with _MockSttServer(transcript=expected_text) as mock_stt:
            models_file = self.data_root / "models.json"
            models_file.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "main": "p-main",
                        "review": "",
                        "plan": "",
                        "vision": "",
                        "atlas": "",
                        "profiles": [
                            {
                                "id": "p-main",
                                "name": "Mock Main",
                                "base_url": mock_stt.base_url,
                                "api_key": "test-main-profile-key-0123456789",
                                "model": "gpt-4o",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            code, body = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe",
                token=self.token,
                body={
                    "audioBase64": base64.b64encode(b"audio-data").decode("ascii"),
                    "mimeType": "audio/wav",
                },
            )
        self.assertEqual(code, 200)
        self.assertEqual(body.get("text"), expected_text)
        self.assertEqual(body.get("provider"), "openai_compatible")

    def test_voice_transcribe_local_stt_command_and_multipart_raw(self):
        script_path = self.data_root / "mock_local_stt.py"
        marker_file = self.data_root / "should-not-exist.txt"
        script_path.write_text(
            "import json, pathlib, sys\n"
            "p = pathlib.Path(sys.argv[1])\n"
            "data = p.read_bytes()\n"
            "print(json.dumps({'text': f'本地转写({len(data)}B): 检查 server.py 与 README.md'}, ensure_ascii=False))\n",
            encoding="utf-8",
        )
        cmd_json = json.dumps([sys.executable, str(script_path), "{file}"])
        with patch.dict(os.environ, {"HARNESS_LOCAL_STT_CMD": cmd_json}):
            # 1) JSON base64
            code, body = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe",
                token=self.token,
                body={
                    "audioBase64": base64.b64encode(b"0123456789").decode("ascii"),
                    "mimeType": "audio/wav",
                    "language": "zh",
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(body.get("provider"), "local_stt")
            self.assertEqual(body.get("text"), "本地转写(10B): 检查 server.py 与 README.md")

            # 2) Raw audio/webm
            code_raw, body_raw = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe?language=en",
                token=self.token,
                body=b"abcdef",
                headers={"Content-Type": "audio/webm"},
            )
            self.assertEqual(code_raw, 200)
            self.assertEqual(body_raw.get("text"), "本地转写(6B): 检查 server.py 与 README.md")

            # 3) Multipart form-data
            boundary = "----TestVoiceMultipart"
            mp_body = (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="language"\r\n\r\nzh\r\n'
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="clip.wav"\r\n'
                f"Content-Type: audio/wav\r\n\r\n"
            ).encode("utf-8") + b"12345678" + f"\r\n--{boundary}--\r\n".encode("utf-8")
            code_mp, body_mp = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe",
                token=self.token,
                body=mp_body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            )
            self.assertEqual(code_mp, 200)
            self.assertEqual(body_mp.get("text"), "本地转写(8B): 检查 server.py 与 README.md")

        # 4) Verify shell metacharacters cannot inject commands (shell=False) and leading-hyphen language is stripped
        self.assertEqual(sv._sanitize_voice_language("--evil-flag"), "")
        self.assertEqual(sv._sanitize_voice_language("-x"), "")
        self.assertEqual(sv._sanitize_voice_language("zh-CN"), "zh-CN")
        inject_cmd = json.dumps([sys.executable, str(script_path), "{file}", f"&& echo pwn > {marker_file}"])
        with patch.dict(os.environ, {"HARNESS_LOCAL_STT_CMD": inject_cmd}):
            code_inj, _ = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe",
                token=self.token,
                body={"audioBase64": base64.b64encode(b"ok").decode("ascii"), "mimeType": "audio/wav"},
            )
            self.assertEqual(code_inj, 200)
            self.assertFalse(marker_file.exists())

    def test_voice_transcribe_validation_400_and_413(self):
        # Malformed JSON -> 400
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/voice/transcribe",
            token=self.token,
            body=b"{not-valid-json",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(body.get("errorCode"), "invalid_request")

        # Missing audioBase64 -> 400
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/voice/transcribe",
            token=self.token,
            body={"mimeType": "audio/webm"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(body.get("errorCode"), "missing_audio")

        # Invalid base64 -> 400
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/voice/transcribe",
            token=self.token,
            body={"audioBase64": "!!!not-base64!!!", "mimeType": "audio/webm"},
        )
        self.assertEqual(code, 400)
        self.assertEqual(body.get("errorCode"), "invalid_audio_base64")

        # Oversized audio -> 413 (patch VOICE_AUDIO_MAX_BYTES to 1024 for fast deterministic test)
        with patch.object(sv, "VOICE_AUDIO_MAX_BYTES", 1024), patch.object(sv, "VOICE_TRANSCRIBE_JSON_LIMIT", 4096):
            big = base64.b64encode(b"x" * 1500).decode("ascii")
            code, body = _http_request(
                "POST",
                f"{self.base_url}/api/v2/voice/transcribe",
                token=self.token,
                body={"audioBase64": big, "mimeType": "audio/wav"},
            )
        self.assertEqual(code, 413)
        self.assertEqual(body.get("errorCode"), "audio_too_large")

    # ── M7-2: First-Run Onboarding /api/v2/onboarding/status & /complete ──

    def _fake_cli_summary(self):
        return {
            "ok": True,
            "engines": [
                {
                    "id": "codex",
                    "name": "Codex CLI",
                    "vendor": "OpenAI",
                    "shortBadge": "Codex",
                    "tier": 1,
                    "installed": True,
                    "enabled": True,
                    "version": "0.99.0",
                    "defaultModel": "gpt-5",
                    "defaultEffort": "medium",
                    "authStatus": {"authenticated": True, "source": "cli", "detail": "Signed in"},
                    "models": [{"id": "gpt-5", "label": "GPT-5"}],
                },
                {
                    "id": "claude",
                    "name": "Claude Code",
                    "vendor": "Anthropic",
                    "shortBadge": "Claude",
                    "tier": 1,
                    "installed": True,
                    "enabled": True,
                    "version": "1.2.0",
                    "defaultModel": "claude-sonnet-4",
                    "defaultEffort": "",
                    "authStatus": {"authenticated": False, "source": "cli", "detail": "Login required"},
                    "models": [{"id": "claude-sonnet-4", "label": "Claude Sonnet 4"}],
                },
                {
                    "id": "gemini",
                    "name": "Gemini CLI",
                    "vendor": "Google",
                    "shortBadge": "Gemini",
                    "tier": 2,
                    "installed": False,
                    "enabled": True,
                    "version": "",
                    "defaultModel": "",
                    "defaultEffort": "",
                    "installHint": "npm i -g @google/gemini-cli",
                    "models": [],
                },
            ],
        }

    def test_onboarding_requires_auth(self):
        code_get, _ = _http_request("GET", f"{self.base_url}/api/v2/onboarding/status")
        self.assertEqual(code_get, 401)
        code_post, _ = _http_request("POST", f"{self.base_url}/api/v2/onboarding/complete", body={"skipped": True})
        self.assertEqual(code_post, 401)

    def test_onboarding_fresh_data_dir_shows_detected_clis_and_starters(self):
        with patch("loop.cli_engines.list_all_engines_summary", return_value=self._fake_cli_summary()):
            code, body = _http_request("GET", f"{self.base_url}/api/v2/onboarding/status", token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(body.get("ok"))
        self.assertTrue(body.get("shouldShow"))
        self.assertEqual(body.get("conversationCount"), 0)
        self.assertEqual(body.get("installedCount"), 2)
        self.assertEqual(body.get("readyCount"), 1)
        self.assertEqual(body.get("needsLoginCount"), 1)
        self.assertEqual([e["status"] for e in body["engines"]], ["ready", "needs_login", "not_installed"])
        self.assertEqual(body["defaultEngine"]["engine"], "codex")
        self.assertEqual(len(body["starterTasks"]), 3)
        for task in body["starterTasks"]:
            self.assertTrue(task["promptZh"] and task["promptEn"])

    def test_onboarding_existing_conversations_never_nags_returning_user(self):
        wb_dir = self.data_root / "runs" / "workbench"
        wb_dir.mkdir(parents=True, exist_ok=True)
        (wb_dir / "registry.json").write_text(
            json.dumps({
                "schemaVersion": 2,
                "workspaces": {},
                "threads": {"conv-existing-1": {"id": "conv-existing-1", "title": "Old chat"}},
                "presets": {},
                "reviews": {},
            }),
            encoding="utf-8",
        )
        with patch("loop.cli_engines.list_all_engines_summary", return_value=self._fake_cli_summary()):
            code, body = _http_request("GET", f"{self.base_url}/api/v2/onboarding/status", token=self.token)
        self.assertEqual(code, 200)
        self.assertFalse(body.get("shouldShow"))
        self.assertEqual(body.get("conversationCount"), 1)

    def test_onboarding_complete_persists_and_applies_permissions(self):
        # 1) Full access without explicit confirmation must be rejected (403)
        code_403, body_403 = _http_request(
            "POST",
            f"{self.base_url}/api/v2/onboarding/complete",
            token=self.token,
            body={
                "completed": True,
                "selectedEngine": {"kind": "cli", "engine": "codex", "model": "gpt-5"},
                "selectedPermissionMode": "full",
                "confirmFullAccess": False,
            },
        )
        self.assertEqual(code_403, 403)
        self.assertEqual(body_403.get("errorCode"), "confirmation")

        # 2) Valid completion with auto permission persists onboarding.json + permission default
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/onboarding/complete",
            token=self.token,
            body={
                "completed": True,
                "skipped": False,
                "selectedEngine": {"kind": "cli", "engine": "codex", "model": "gpt-5"},
                "selectedPermissionMode": "auto",
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(body.get("ok"))
        self.assertFalse(body.get("shouldShow"))
        self.assertTrue(body.get("completed"))
        self.assertFalse(body.get("skipped"))
        self.assertEqual(body.get("permissionMode"), "auto")
        self.assertEqual(PERM.default_profile()["mode"], "auto")

        saved = json.loads((self.data_root / "onboarding.json").read_text(encoding="utf-8"))
        self.assertTrue(saved["completed"])
        self.assertEqual(saved["selectedEngine"]["engine"], "codex")
        self.assertEqual(saved["selectedPermissionMode"], "auto")
        self.assertTrue(saved["completedAt"])

        # Subsequent GET status must report shouldShow=False
        with patch("loop.cli_engines.list_all_engines_summary", return_value=self._fake_cli_summary()):
            code_get, body_get = _http_request("GET", f"{self.base_url}/api/v2/onboarding/status", token=self.token)
        self.assertEqual(code_get, 200)
        self.assertFalse(body_get.get("shouldShow"))
        self.assertTrue(body_get.get("completed"))

    def test_onboarding_skip_via_status_post_alias_persists(self):
        code, body = _http_request(
            "POST",
            f"{self.base_url}/api/v2/onboarding/status",
            token=self.token,
            body={"skipped": True},
        )
        self.assertEqual(code, 200)
        self.assertTrue(body.get("skipped"))
        self.assertFalse(body.get("completed"))
        self.assertFalse(body.get("shouldShow"))

        with patch("loop.cli_engines.list_all_engines_summary", return_value=self._fake_cli_summary()):
            code_get, body_get = _http_request("GET", f"{self.base_url}/api/v2/onboarding/status", token=self.token)
        self.assertEqual(code_get, 200)
        self.assertFalse(body_get.get("shouldShow"))
        self.assertTrue(body_get.get("skipped"))


if __name__ == "__main__":
    unittest.main()
