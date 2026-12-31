"""CLI engines, warm pool, MCP, plugins, skills, slash commands, agent tools, and voice/STT handlers."""

from __future__ import annotations

import base64
import email.parser
import json
import logging
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


VOICE_MIME_TO_EXT: dict[str, str] = {
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
    "application/octet-stream": ".webm",
}


def voice_mime_to_ext(sv, raw_mime: str) -> tuple[str, str]:
    base = str(raw_mime or "").split(";", 1)[0].strip().lower()
    mapping = getattr(sv, "_VOICE_MIME_TO_EXT", VOICE_MIME_TO_EXT)
    if base in mapping:
        return base, mapping[base]
    return "audio/webm", ".webm"


def sanitize_voice_language(raw: object) -> str:
    val = str(raw or "").strip()
    if not val or val.lower() == "auto":
        return ""
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,23}", val):
        return val
    return ""


def redact_secret_text(sv, text: str, *secrets: str) -> str:
    out = str(text or "")
    for sec in secrets:
        s = str(sec or "").strip()
        if len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    return sv.scrub(out)


def read_voice_stt_file(sv) -> dict:
    cfg = sv._read_json(sv.P.data_root() / "voice_stt.json", {})
    return cfg if isinstance(cfg, dict) else {}


def resolve_voice_stt_provider(sv) -> dict | None:
    file_cfg = sv._read_voice_stt_file()
    env_url = (os.environ.get("HARNESS_STT_BASE_URL") or "").strip()
    env_key = (os.environ.get("HARNESS_STT_API_KEY") or "").strip()
    env_model = (os.environ.get("HARNESS_STT_MODEL") or "").strip()
    file_url = str(file_cfg.get("baseUrl") or file_cfg.get("base_url") or "").strip()
    file_key = str(file_cfg.get("apiKey") or file_cfg.get("api_key") or "").strip()
    file_model = str(file_cfg.get("model") or "").strip()

    stt_url = env_url or file_url
    stt_key = env_key or file_key
    stt_model = env_model or file_model or "whisper-1"

    if stt_url:
        if not (stt_url.startswith("http://") or stt_url.startswith("https://")):
            return {"invalid": True, "error": "HARNESS_STT_BASE_URL 必须以 http:// 或 https:// 开头"}
        return {"base_url": stt_url, "api_key": stt_key, "model": stt_model, "explicit": True}

    if stt_key:
        fallback_url = "https://api.openai.com/v1"
        try:
            from loop import models as _MD
            resolved = _MD.resolve("main")
            cand = str(resolved.get("base_url") or "").strip()
            host = (urllib.parse.urlsplit(cand).hostname or "").lower()
            if (cand.startswith("http://") or cand.startswith("https://")) and not host.endswith("anthropic.com"):
                fallback_url = cand
        except Exception:
            pass
        return {"base_url": fallback_url, "api_key": stt_key, "model": stt_model, "explicit": True}

    try:
        from loop import models as _MD
        resolved = _MD.resolve("main")
        cand_url = str(resolved.get("base_url") or "").strip()
        cand_key = str(resolved.get("api_key") or "").strip()
        host = (urllib.parse.urlsplit(cand_url).hostname or "").lower()
        if (
            cand_url
            and cand_key
            and (cand_url.startswith("http://") or cand_url.startswith("https://"))
            and not host.endswith("anthropic.com")
        ):
            return {"base_url": cand_url, "api_key": cand_key, "model": stt_model, "explicit": False}
    except Exception:
        pass
    return None


def resolve_local_stt_cmd(sv) -> list[str]:
    file_cfg = sv._read_voice_stt_file()
    raw = (os.environ.get("HARNESS_LOCAL_STT_CMD") or "").strip()
    if not raw:
        raw_cfg = file_cfg.get("localCmd") or file_cfg.get("local_cmd")
        if isinstance(raw_cfg, list):
            parts = [str(item).strip() for item in raw_cfg if isinstance(item, str) and str(item).strip()]
            if any("\x00" in p or "\r" in p or "\n" in p for p in parts):
                return []
            return parts
        raw = str(raw_cfg or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        parts = [str(item).strip() for item in parsed if isinstance(item, str) and str(item).strip()]
        if any("\x00" in p or "\r" in p or "\n" in p for p in parts):
            return []
        return parts
    try:
        tokens = shlex.split(raw, posix=(os.name != "nt"))
    except ValueError:
        return []
    cleaned: list[str] = []
    for tok in tokens:
        t = tok.strip()
        if len(t) >= 2 and ((t[0] == '"' and t[-1] == '"') or (t[0] == "'" and t[-1] == "'")):
            t = t[1:-1]
        if not t or "\x00" in t or "\r" in t or "\n" in t:
            continue
        cleaned.append(t)
    return cleaned


def voice_stt_timeout(env_name: str, default: float = 45.0) -> float:
    raw = (os.environ.get(env_name) or "").strip()
    try:
        val = float(raw) if raw else default
    except ValueError:
        val = default
    return max(5.0, min(120.0, val))


def build_stt_multipart(
    audio_bytes: bytes,
    *,
    mime_type: str,
    ext: str,
    model: str,
    language: str,
) -> tuple[bytes, str]:
    boundary = "----ModotVoiceBoundary" + uuid.uuid4().hex
    parts: list[bytes] = []

    def _add_field(name: str, value: str) -> None:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )

    _add_field("model", model)
    _add_field("response_format", "json")
    if language:
        _add_field("language", language)

    safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ".webm"
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="dictation{safe_ext}"\r\n'
            f"Content-Type: {mime_type}\r\n\r\n"
        ).encode("utf-8")
        + audio_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def transcribe_via_openai_compat(
    sv,
    audio_bytes: bytes,
    *,
    mime_type: str,
    ext: str,
    language: str,
    cfg: dict,
) -> tuple[int, dict, bool]:
    """Send audio to an OpenAI-compatible /audio/transcriptions endpoint.

    Returns (http_status, payload_dict, endpoint_unsupported_flag).
    """
    started = time.monotonic()
    base = str(cfg.get("base_url") or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/responses", "/messages"):
        if base.endswith(suffix):
            base = base[:-len(suffix)].rstrip("/")
            break
    endpoint = base if base.endswith("/audio/transcriptions") else (base + "/audio/transcriptions")
    api_key = str(cfg.get("api_key") or "").strip()
    model = str(cfg.get("model") or "whisper-1").strip() or "whisper-1"

    body_bytes, content_type = sv._build_stt_multipart(
        audio_bytes,
        mime_type=mime_type,
        ext=ext,
        model=model,
        language=language,
    )
    headers = {
        "Content-Type": content_type,
        "Accept": "application/json",
        "User-Agent": "Modot-Voice/1",
    }
    if api_key:
        headers["Authorization"] = "Bearer " + api_key

    req = urllib.request.Request(endpoint, data=body_bytes, headers=headers, method="POST")
    timeout_sec = sv._voice_stt_timeout("HARNESS_STT_TIMEOUT", 45.0)
    host = (urllib.parse.urlsplit(endpoint).hostname or "").lower()
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )
    try:
        with opener.open(req, timeout=timeout_sec) as resp:
            raw = resp.read(2 * 1024 * 1024)
            decoded = raw.decode("utf-8", "replace").strip()
    except urllib.error.HTTPError as err:
        try:
            err_raw = err.read(2048).decode("utf-8", "replace").strip()
        except Exception:
            err_raw = ""
        err_safe = sv._redact_secret_text(err_raw, api_key)[:300]
        unsupported = int(err.code) in (404, 405, 501)
        if int(err.code) in (401, 403):
            return 502, {
                "ok": False,
                "code": "stt_auth_failed",
                "errorCode": "stt_auth_failed",
                "error": "语音识别服务鉴权失败，请检查 STT API Key 配置。",
                "errorEn": "Speech-to-text authentication failed. Check your STT API key.",
                "upstreamStatus": int(err.code),
            }, False
        return 502, {
            "ok": False,
            "code": "stt_upstream_error",
            "errorCode": "stt_upstream_error",
            "error": f"语音识别服务返回错误（HTTP {err.code}）" + (f"：{err_safe}" if err_safe else ""),
            "errorEn": f"Speech-to-text provider returned HTTP {err.code}.",
            "upstreamStatus": int(err.code),
        }, unsupported
    except (TimeoutError, socket.timeout):
        return 504, {
            "ok": False,
            "code": "stt_timeout",
            "errorCode": "stt_timeout",
            "error": "语音识别请求超时，请稍后重试。",
            "errorEn": "Speech-to-text request timed out. Please try again.",
        }, False
    except (urllib.error.URLError, OSError) as err:
        reason = sv._redact_secret_text(str(getattr(err, "reason", err)), api_key)[:240]
        return 502, {
            "ok": False,
            "code": "stt_network_error",
            "errorCode": "stt_network_error",
            "error": f"无法连接语音识别服务：{reason}",
            "errorEn": f"Could not reach speech-to-text provider: {reason}",
        }, False

    text = ""
    detected_lang = language
    if decoded.startswith("{"):
        try:
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or parsed.get("transcript") or "").strip()
                if isinstance(parsed.get("language"), str) and parsed["language"].strip():
                    detected_lang = parsed["language"].strip()
        except ValueError:
            text = decoded
    else:
        text = decoded

    return 200, {
        "ok": True,
        "text": text,
        "provider": "openai_compatible",
        "model": model,
        "language": detected_lang,
        "durationMs": int((time.monotonic() - started) * 1000),
    }, False


def transcribe_via_local_cmd(
    sv,
    audio_bytes: bytes,
    *,
    ext: str,
    language: str,
    cmd_argv: list[str],
) -> tuple[int, dict]:
    started = time.monotonic()
    safe_ext = ext if re.fullmatch(r"\.[a-z0-9]{1,8}", ext) else ".webm"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="modot-voice-", suffix=safe_ext, delete=False) as tf:
            tf.write(audio_bytes)
            tmp_path = Path(tf.name)
        argv: list[str] = []
        replaced_file = False
        for tok in cmd_argv:
            item = tok
            if "{file}" in item or "{input}" in item:
                item = item.replace("{file}", str(tmp_path)).replace("{input}", str(tmp_path))
                replaced_file = True
            if "{language}" in item:
                item = item.replace("{language}", language)
            argv.append(item)
        if not replaced_file:
            argv.append(str(tmp_path))

        run_kwargs: dict = {
            "shell": False,
            "capture_output": True,
            "timeout": sv._voice_stt_timeout("HARNESS_LOCAL_STT_TIMEOUT", 45.0),
            "env": {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        }
        if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        proc = subprocess.run(argv, **run_kwargs)
    except subprocess.TimeoutExpired:
        return 504, {
            "ok": False,
            "code": "local_stt_timeout",
            "errorCode": "local_stt_timeout",
            "error": "本地语音识别命令超时。",
            "errorEn": "Local speech-to-text command timed out.",
        }
    except OSError as err:
        return 502, {
            "ok": False,
            "code": "local_stt_unavailable",
            "errorCode": "local_stt_unavailable",
            "error": f"本地语音识别命令无法启动：{sv._redact_secret_text(str(err))[:200]}",
            "errorEn": "Local speech-to-text command could not be started.",
        }
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    stdout_txt = (proc.stdout or b"").decode("utf-8", "replace").strip()
    stderr_txt = (proc.stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        detail = sv._redact_secret_text(stderr_txt or stdout_txt)[:240]
        return 502, {
            "ok": False,
            "code": "local_stt_failed",
            "errorCode": "local_stt_failed",
            "error": f"本地语音识别执行失败（exit {proc.returncode}）" + (f"：{detail}" if detail else ""),
            "errorEn": f"Local speech-to-text failed (exit {proc.returncode}).",
        }

    text = stdout_txt
    detected_lang = language
    if stdout_txt.startswith("{"):
        try:
            parsed = json.loads(stdout_txt)
            if isinstance(parsed, dict):
                text = str(parsed.get("text") or parsed.get("transcript") or "").strip()
                if isinstance(parsed.get("language"), str) and parsed["language"].strip():
                    detected_lang = parsed["language"].strip()
        except ValueError:
            text = stdout_txt

    return 200, {
        "ok": True,
        "text": text,
        "provider": "local_stt",
        "model": Path(cmd_argv[0]).name if cmd_argv else "local",
        "language": detected_lang,
        "durationMs": int((time.monotonic() - started) * 1000),
    }


def voice_transcribe_bytes(
    sv,
    audio_bytes: bytes,
    *,
    mime_type: str,
    language: str,
    prompt: str = "",
    mode_override: str = "",
) -> tuple[int, dict]:
    if not audio_bytes:
        return 400, {
            "ok": False,
            "code": "empty_audio",
            "errorCode": "empty_audio",
            "error": "未收到有效音频数据。",
            "message": "未收到有效音频数据。",
            "errorEn": "No audio data received.",
        }
    max_bytes = int(getattr(sv, "VOICE_AUDIO_MAX_BYTES", 16 * 1024 * 1024))
    if len(audio_bytes) > max_bytes:
        return 413, {
            "ok": False,
            "code": "audio_too_large",
            "errorCode": "audio_too_large",
            "error": "音频体积超过 16 MiB 上限。",
            "message": "音频体积超过 16 MiB 上限。",
            "errorEn": "Audio payload exceeds the 16 MiB limit.",
        }

    from loop import voice_stt as _vstt
    return _vstt.transcribe_audio(
        audio_bytes,
        mime_type,
        sv.P.data_root(),
        language=language,
        prompt=prompt,
        mode_override=mode_override,
        max_bytes=max_bytes,
    )


def post_voice_transcribe(handler, sv, q):
    content_type = (handler.headers.get("Content-Type") or "application/json").strip()
    ct_lower = content_type.split(";", 1)[0].strip().lower()
    language = (q.get("language") or [handler.headers.get("X-Audio-Language") or ""])[0]
    prompt = (q.get("prompt") or [handler.headers.get("X-Audio-Prompt") or ""])[0]
    mode_override = (q.get("mode") or [handler.headers.get("X-Audio-Mode") or ""])[0]
    mime_type = handler.headers.get("X-Audio-Mime-Type") or "audio/webm"
    audio_bytes = b""

    if ct_lower == "application/json" or ct_lower == "":
        raw, err_resp = handler._read_bounded_raw_body(
            sv.VOICE_TRANSCRIBE_JSON_LIMIT,
            "音频体积超过 16 MiB 上限。",
        )
        if raw is None:
            return err_resp
        try:
            body = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
        except (ValueError, UnicodeError):
            return handler._json(
                {
                    "ok": False,
                    "code": "invalid_request",
                    "errorCode": "invalid_request",
                    "error": "请求体必须是合法 JSON 对象。",
                    "message": "请求体必须是合法 JSON 对象。",
                },
                400,
            )
        b64_raw = body.get("audioBase64")
        if not isinstance(b64_raw, str) or not b64_raw.strip():
            return handler._json(
                {
                    "ok": False,
                    "code": "missing_audio",
                    "errorCode": "missing_audio",
                    "error": "缺少 audioBase64 音频字段。",
                    "message": "缺少 audioBase64 音频字段。",
                },
                400,
            )
        b64_clean = b64_raw.strip()
        if b64_clean.startswith("data:"):
            header, sep, payload_part = b64_clean.partition(",")
            if not sep or ";base64" not in header.lower():
                return handler._json(
                    {
                        "ok": False,
                        "code": "invalid_audio_base64",
                        "errorCode": "invalid_audio_base64",
                        "error": "无效的音频 data URL。",
                        "message": "无效的音频 data URL。",
                    },
                    400,
                )
            if not body.get("mimeType"):
                mime_match = header[5:].split(";", 1)[0].strip()
                if mime_match:
                    mime_type = mime_match
            b64_clean = payload_part.strip()
        b64_compact = re.sub(r"\s+", "", b64_clean)
        if not b64_compact:
            return handler._json(
                {
                    "ok": False,
                    "code": "empty_audio",
                    "errorCode": "empty_audio",
                    "error": "未收到有效音频数据。",
                    "message": "未收到有效音频数据。",
                },
                400,
            )
        if len(b64_compact) > 4 * ((sv.VOICE_AUDIO_MAX_BYTES + 2) // 3) + 16:
            return handler._json(
                {
                    "ok": False,
                    "code": "audio_too_large",
                    "errorCode": "audio_too_large",
                    "error": "音频体积超过 16 MiB 上限。",
                    "message": "音频体积超过 16 MiB 上限。",
                },
                413,
            )
        try:
            audio_bytes = base64.b64decode(b64_compact, validate=True)
        except Exception:
            return handler._json(
                {
                    "ok": False,
                    "code": "invalid_audio_base64",
                    "errorCode": "invalid_audio_base64",
                    "error": "音频 Base64 编码无效。",
                    "message": "音频 Base64 编码无效。",
                },
                400,
            )
        if isinstance(body.get("mimeType"), str) and body["mimeType"].strip():
            mime_type = body["mimeType"].strip()
        if isinstance(body.get("language"), str) and body["language"].strip():
            language = body["language"].strip()
        if isinstance(body.get("prompt"), str) and body["prompt"].strip():
            prompt = body["prompt"].strip()
        raw_mode = body.get("mode") if isinstance(body.get("mode"), str) else body.get("modeOverride")
        if isinstance(raw_mode, str) and raw_mode.strip():
            mode_override = raw_mode.strip()
    elif ct_lower == "multipart/form-data":
        raw, err_resp = handler._read_bounded_raw_body(
            sv.VOICE_TRANSCRIBE_MULTIPART_LIMIT,
            "音频体积超过 16 MiB 上限。",
        )
        if raw is None:
            return err_resp
        try:
            msg = email.parser.BytesParser().parsebytes(
                f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("utf-8") + raw
            )
            if not msg.is_multipart():
                raise ValueError("not multipart")
            for part in msg.walk():
                if part.is_multipart():
                    continue
                field_name = (part.get_param("name", header="content-disposition") or "").strip().lower()
                payload = part.get_payload(decode=True) or b""
                if field_name in ("file", "audio"):
                    audio_bytes = payload
                    part_ct = part.get_content_type()
                    if part_ct and part_ct != "text/plain":
                        mime_type = part_ct
                elif field_name == "language":
                    language = payload.decode("utf-8", "replace").strip()
                elif field_name == "prompt":
                    prompt = payload.decode("utf-8", "replace").strip()
                elif field_name in ("mode", "mode_override", "modeoverride"):
                    mode_override = payload.decode("utf-8", "replace").strip()
                elif field_name in ("mimetype", "mime_type"):
                    mime_type = payload.decode("utf-8", "replace").strip() or mime_type
        except Exception:
            return handler._json(
                {
                    "ok": False,
                    "code": "invalid_multipart",
                    "errorCode": "invalid_multipart",
                    "error": "无法解析 multipart 音频请求。",
                    "message": "无法解析 multipart 音频请求。",
                },
                400,
            )
    elif ct_lower.startswith("audio/") or ct_lower in ("video/webm", "application/octet-stream"):
        raw, err_resp = handler._read_bounded_raw_body(
            sv.VOICE_AUDIO_MAX_BYTES,
            "音频体积超过 16 MiB 上限。",
        )
        if raw is None:
            return err_resp
        audio_bytes = raw
        if ct_lower != "application/octet-stream":
            mime_type = content_type
    else:
        return handler._json(
            {
                "ok": False,
                "code": "unsupported_media_type",
                "errorCode": "unsupported_media_type",
                "error": "不支持的音频请求 Content-Type。",
                "message": "不支持的音频请求 Content-Type。",
            },
            415,
        )

    code, result = sv._voice_transcribe_bytes(
        audio_bytes,
        mime_type=mime_type,
        language=language,
        prompt=prompt,
        mode_override=mode_override,
    )
    return handler._json(result, code)


def get_voice_status(handler, sv, q):
    _ = q
    from loop import voice_stt as _vstt
    result = _vstt.get_voice_status(sv.P.data_root())
    code = 200 if result.get("ok", True) else int(result.get("httpStatus") or 500)
    return handler._json(result, code)


def post_voice_settings(handler, sv, body):
    if not isinstance(body, dict):
        return handler._json(
            {
                "ok": False,
                "code": "invalid_request",
                "errorCode": "invalid_request",
                "error": "请求体必须是合法 JSON 对象。",
                "message": "请求体必须是合法 JSON 对象。",
            },
            400,
        )
    from loop import voice_stt as _vstt
    result = _vstt.save_voice_settings(sv.P.data_root(), body)
    code = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
    return handler._json(result, code)


def post_voice_local_model_download(handler, sv, body):
    from loop import voice_stt as _vstt
    mirror_url = None
    if isinstance(body, dict):
        raw_mirror = body.get("mirrorUrl")
        if raw_mirror is None:
            raw_mirror = body.get("mirror_url")
        if isinstance(raw_mirror, str) and raw_mirror.strip():
            mirror_url = raw_mirror.strip()
    result = _vstt.start_local_model_download(sv.P.data_root(), mirror_url=mirror_url)
    code = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
    return handler._json(result, code)


def post_voice_local_model_cancel(handler, sv, body):
    _ = body
    from loop import voice_stt as _vstt
    result = _vstt.cancel_local_model_download(sv.P.data_root())
    code = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
    return handler._json(result, code)


def delete_voice_local_model(handler, sv):
    from loop import voice_stt as _vstt
    result = _vstt.delete_local_model(sv.P.data_root())
    code = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
    return handler._json(result, code)


def post_cli_mcp_call(handler, sv, body):
    from loop import cli_engines as _ce
    auth_ctx = getattr(handler, "_mcp_auth", None) or _ce.authorize_mcp_token(
        handler.headers.get("X-Modot-Mcp-Token") or ""
    )
    if auth_ctx is None:
        return handler._deny()
    result = _ce.dispatch_mcp_call(auth_ctx, body if isinstance(body, dict) else {}, sv)
    status = 200 if result.get("ok") else int(result.get("httpStatus") or 400)
    return handler._json(result, status)


def post_cli_warm_turn(handler, sv, body):
    from loop import agent_gateway as _ag_warm, cli_engines as _ce, cli_warm_pool as _cwp
    auth_ctx = getattr(handler, "_mcp_auth", None) or _ce.authorize_mcp_token(
        handler.headers.get("X-Modot-Mcp-Token") or ""
    )
    if auth_ctx is None or not isinstance(body, dict):
        return handler._deny()
    conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
    if not conv_id:
        return handler._json({"ok": False, "error": "missing_conversation_id", "submitted": False, "safeFallback": True}, 400)
    engine_id = str(body.get("engineId") or "agy").strip().lower()
    pool = _cwp.get_pool(engine_id)
    if pool is None:
        return handler._json(
            {
                "ok": False,
                "code": "warm_pool_unsupported",
                "error": f"引擎 {engine_id} 未启用常驻暖池",
                "submitted": False,
                "safeFallback": True,
            },
            400,
        )
    from loop import permissions as _perm_warm
    eff_pm = str(body.get("permissionMode") or auth_ctx.get("permissionMode") or "workspace").strip()
    try:
        _w_prof = _perm_warm.profile(conv_id)
        if isinstance(_w_prof, dict) and _w_prof.get("mode"):
            eff_pm = str(_w_prof["mode"]).strip()
    except Exception:
        pass
    raw_groups = body.get("mcpGroups")
    if isinstance(raw_groups, list):
        allowed = set(auth_ctx.get("groups") or [])
        eff_groups = [str(g) for g in raw_groups if (not allowed or str(g) in allowed)]
    else:
        eff_groups = list(auth_ctx.get("groups") or [])
    cfg_eng = (_ce.load_config().get("engines") or {}).get(engine_id) or {}
    exe_resolved, _ = _ce.detect_executable(engine_id, configured_path=str(cfg_eng.get("executablePath") or ""))
    if not exe_resolved:
        return handler._json(
            {
                "ok": False,
                "code": "cli_not_installed",
                "error": f"本机未检测到 {engine_id} 可执行文件",
                "submitted": False,
                "safeFallback": True,
            },
            503,
        )
    mcp_url = str(body.get("mcpEndpoint") or "").strip()
    if not mcp_url and _ag_warm.origin:
        mcp_url = _ag_warm.origin.rstrip("/") + "/api/v2/cli-engines/mcp-call"
    run_id = str(body.get("runId") or auth_ctx.get("runId") or "")
    dispatch_id = str(body.get("dispatchId") or "").strip() or f"wd_{uuid.uuid4().hex}"
    try:
        rec, _created = _cwp.DISPATCH_MANAGER.start_or_get_dispatch(
            pool=pool,
            dispatch_id=dispatch_id,
            conversation_id=conv_id,
            engine_id=engine_id,
            run_id=run_id,
            turn_kwargs={
                "conversation_id": conv_id,
                "run_id": run_id,
                "prompt": str(body.get("prompt") or ""),
                "cwd": str(body.get("cwd") or ""),
                "exe": exe_resolved,
                "model": str(body.get("model") or ""),
                "effort": str(body.get("effort") or ""),
                "permission_mode": eff_pm,
                "resume_session_id": str(body.get("resumeSessionId") or ""),
                "mcp_endpoint": mcp_url,
                "mcp_groups": eff_groups,
                "extra_read_dirs": [str(x) for x in (body.get("extraReadDirs") or []) if x],
            },
        )
    except ValueError as exc:
        return handler._json(
            {"ok": False, "code": "dispatch_conflict", "error": str(exc), "submitted": False, "safeFallback": False},
            409,
        )
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.send_header("X-Modot-Dispatch-Id", rec.dispatch_id)
    handler._cors()
    handler.end_headers()
    handler.close_connection = True
    try:
        for line in _cwp.DISPATCH_MANAGER.stream_dispatch(rec, from_seq=0, include_attach_header=False):
            handler.wfile.write((line + "\n").encode("utf-8"))
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        pass
    except Exception as exc:
        try:
            err_line = json.dumps({"_modot_warm_end": True, "error": str(exc)[:600]}, ensure_ascii=False) + "\n"
            handler.wfile.write(err_line.encode("utf-8"))
            handler.wfile.flush()
        except OSError:
            pass
    return None


def post_cli_warm_attach(handler, body):
    from loop import cli_engines as _ce, cli_warm_pool as _cwp
    auth_ctx = getattr(handler, "_mcp_auth", None) or _ce.authorize_mcp_token(
        handler.headers.get("X-Modot-Mcp-Token") or ""
    )
    if auth_ctx is None or not isinstance(body, dict):
        return handler._deny()
    conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
    engine_id = str(body.get("engineId") or "").strip().lower()
    dispatch_id = str(body.get("dispatchId") or "").strip()
    try:
        from_seq = max(0, int(body.get("fromSeq") or 0))
    except (TypeError, ValueError):
        from_seq = 0
    rec = _cwp.DISPATCH_MANAGER.get_dispatch(dispatch_id, conversation_id=conv_id, engine_id=engine_id)
    if rec is None:
        return handler._json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
    handler.send_response(200)
    handler.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "close")
    handler.send_header("X-Modot-Dispatch-Id", rec.dispatch_id)
    handler._cors()
    handler.end_headers()
    handler.close_connection = True
    try:
        for line in _cwp.DISPATCH_MANAGER.stream_dispatch(rec, from_seq=from_seq, include_attach_header=True):
            handler.wfile.write((line + "\n").encode("utf-8"))
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        pass
    return None


def post_cli_warm_status(handler, body):
    from loop import cli_engines as _ce, cli_warm_pool as _cwp
    auth_ctx = getattr(handler, "_mcp_auth", None) or _ce.authorize_mcp_token(
        handler.headers.get("X-Modot-Mcp-Token") or ""
    )
    if auth_ctx is None or not isinstance(body, dict):
        return handler._deny()
    conv_id = str(auth_ctx.get("conversationId") or body.get("conversationId") or "").strip()
    engine_id = str(body.get("engineId") or "").strip().lower()
    dispatch_id = str(body.get("dispatchId") or "").strip()
    try:
        from_seq = max(0, int(body.get("fromSeq") or 0))
    except (TypeError, ValueError):
        from_seq = 0
    include_frames = bool(body.get("includeFrames"))
    snap = _cwp.DISPATCH_MANAGER.status_snapshot(
        dispatch_id,
        conversation_id=conv_id,
        engine_id=engine_id,
        from_seq=from_seq,
        include_frames=include_frames,
    )
    if snap is None:
        return handler._json({"ok": False, "found": False, "code": "dispatch_not_found"}, 404)
    return handler._json(snap, 200)


def post_cli_warm_stop(handler, body):
    from loop import cli_engines as _ce, cli_warm_pool as _cwp
    auth_ctx = getattr(handler, "_mcp_auth", None) or _ce.authorize_mcp_token(
        handler.headers.get("X-Modot-Mcp-Token") or ""
    )
    if auth_ctx is None:
        return handler._deny()
    conv_id = str(
        auth_ctx.get("conversationId")
        or (body.get("conversationId") if isinstance(body, dict) else "")
        or ""
    ).strip()
    engine_id = str((body.get("engineId") if isinstance(body, dict) else "") or "").strip().lower()
    dispatch_id = str((body.get("dispatchId") if isinstance(body, dict) else "") or "").strip()
    run_id = str((body.get("runId") if isinstance(body, dict) else "") or "").strip()
    stop_res = (
        _cwp.abort_dispatch(conv_id, engine_id=engine_id, dispatch_id=dispatch_id, run_id=run_id)
        if conv_id
        else {"stopped": False, "stale": False, "engines": {}, "dispatchId": dispatch_id}
    )
    return handler._json({"ok": True, **stop_res}, 200)


def get_skill_catalog(handler, sv, path, q, managed_skills):
    from loop import skills as _SK
    if path == "/api/skills":
        items = _SK.scan(sv.ROOT)
        if managed_skills:
            for item in items:
                try:
                    item["source"] = _SK.source_token(Path(item["dir"]) / _SK.SKILL_FILE)
                except OSError:
                    item["source"] = None
        return handler._json({
            "ok": True,
            "skills": items,
            "roots": [{"level": lv, "dir": str(p)} for lv, p in _SK.roots(sv.ROOT)],
        })

    nm = urllib.parse.unquote(path[len("/api/skills/"):].strip("/"))
    expected = q.get("source", [None])[0] if managed_skills else None
    out = _SK.load(nm, sv.ROOT, model=False, expected_source=expected)
    return handler._json(
        out,
        200 if out.get("ok") else 409 if out.get("code") == "skill_changed" else 404,
    )


def get_external_tools(handler, sv, path, managed_tools):
    from loop import mcp as _MCP
    if path == "/api/mcp":
        servers = _MCP.load_config()
        rows = []
        for nm, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            rows.append({
                "name": nm,
                "transport": "http" if cfg.get("url") else "stdio",
                "target": str(cfg.get("url") or cfg.get("command") or ""),
                "disabled": bool(cfg.get("disabled")),
                "deny": list(cfg.get("deny") or []),
                "allow": list(cfg.get("allow") or []),
                "approval": str(cfg.get("default_tools_approval_mode") or "prompt"),
                "budget": int(cfg.get("output_token_limit") or 8000),
            })
        return handler._json({"ok": True, "servers": rows, "config": str(_MCP._cfg_path())})

    from loop.evidence_redaction import redact
    nm = urllib.parse.unquote(path[len("/api/mcp/"):-len("/probe")].strip("/"))
    cfg = _MCP.load_config().get(nm)
    if not isinstance(cfg, dict):
        return handler._json({"error": "没有这个服务器：%s" % nm}, 404)
    client = _MCP.HttpClient(nm, cfg, sv.ROOT) if cfg.get("url") else _MCP.StdioClient(nm, cfg, sv.ROOT)
    try:
        if not client.start():
            return handler._json({"ok": False, "error": redact(client.err or "连不上")}, 502 if managed_tools else 200)
        client.err = ""
        tools = client.list_tools()
        if client.err:
            return handler._json({"ok": False, "error": redact(client.err)}, 502 if managed_tools else 200)
    finally:
        client.close()
    out = []
    for t in tools:
        tn = str(t.get("name") or "").strip()
        if not tn:
            continue
        denied = _MCP._is_denied(tn, cfg)
        out.append({
            "name": tn,
            "desc": str(t.get("description") or "")[:160],
            "denied": denied,
            "need_approval": False if denied else _MCP._need_approval(tn, cfg),
        })
    return handler._json({"ok": True, "tools": out})


def post_agent_tools(handler, sv, body):
    from loop import agent_gateway, workbench
    ident = agent_gateway.authorize(handler.headers.get("X-Harness-Agent-Token"), sv)
    if not ident:
        return handler._deny()
    try:
        directory = sv._resolve_sid(ident)
        watch = sv.CTRL.StopWatch(sv.CTRL.path(directory)) if directory else None

        def validate_live():
            if (
                agent_gateway.authorize(handler.headers.get("X-Harness-Agent-Token"), sv) != ident
                or not watch
                or watch.immediate()
            ):
                raise workbench.Problem("expired_run", "所属运行已结束或能力已轮换，未启动新操作", 403)

        return handler._json(agent_gateway.dispatch(ident, body, validate_live, sv))
    except workbench.Problem as error:
        return handler._json({"ok": False, "code": error.code, "error": error.message}, error.status)


def post_skill_install(handler, sv, body):
    from loop import skills as _SK
    raw64 = str(body.get("data") or "")
    if raw64.startswith("data:"):
        raw64 = raw64.split(",", 1)[-1]
    try:
        blob = base64.b64decode(raw64, validate=False)
    except Exception as e:
        return handler._json({"error": "包体解不开：%s" % e}, 400)
    if not blob:
        return handler._json({"error": "没收到包体"}, 400)
    if len(blob) > sv.SKILL_ARCHIVE_LIMIT:
        return handler._json({"error": "压缩包超过 30 MiB，没装"}, 413)
    level = "project" if body.get("level") == "project" else "user"
    out = _SK.install_zip(blob, level=level, repo_root=sv.ROOT, overwrite=bool(body.get("overwrite")))
    return handler._json(out, 200 if out.get("ok") else (409 if out.get("already") else 400))


def post_skill_remove(handler, sv, path, body):
    from loop import skills as _SK
    nm = str(body.get("name") or "").strip()
    confirmed = body.get("confirm") is True if path == sv.SKILL_REMOVE_ROUTE else bool(body.get("confirm"))
    if not confirmed:
        return handler._json({"error": "卸载要带 confirm: true"}, 400)
    if not nm:
        return handler._json({"error": "没说要卸哪个"}, 400)
    hit = [x for x in _SK.scan(sv.ROOT) if x["name"] == nm]
    if not hit:
        return handler._json({"error": "没有这个技能：%s" % nm}, 404)
    directory = Path(hit[0]["dir"])
    if directory.is_symlink() or directory.is_junction():
        return handler._json({"error": "此技能目录为链接，请在文件系统中管理原目录"}, 400)
    target = directory.resolve()
    ok_root = False
    for _lv, _r in _SK.roots(sv.ROOT):
        try:
            _rr = Path(_r).resolve()
        except OSError:
            continue
        if target.parent == _rr:
            ok_root = True
            break
    if not ok_root:
        return handler._json({"error": "这个路径不在技能目录下，不删：%s" % target}, 400)
    if path == sv.SKILL_REMOVE_ROUTE:
        try:
            current = _SK.source_token(target / _SK.SKILL_FILE)
        except OSError:
            current = None
        if not current or body.get("source") != current:
            return handler._json({"code": "skill_changed", "error": "技能来源或正文已变化，请重新打开技能确认"}, 409)
    try:
        shutil.rmtree(target)
    except OSError as e:
        return handler._json({"error": "删不掉：%s" % e}, 500)
    return handler._json({"ok": True, "name": nm})


def get_slash_command(handler, sv, path):
    from loop import commands as _CMD
    if path == "/api/commands":
        return handler._json({
            "ok": True,
            "commands": _CMD.scan(sv.ROOT),
            "roots": [{"level": lv, "dir": str(p)} for lv, p in _CMD.roots(sv.ROOT)],
        })

    nm = urllib.parse.unquote(path[len("/api/commands/"):].strip("/"))
    out = _CMD.load(nm, sv.ROOT)
    return handler._json(out, 200 if out.get("ok") else 404)


def post_slash_command_expand(handler, sv, body):
    from loop import commands as _CMD
    nm = str(body.get("name") or "").strip()
    out = _CMD.render(nm, str(body.get("args") or ""), sv.ROOT)
    return handler._json(out, 200 if out.get("ok") else 404)


def reload_host_mcp_from_config(config_arg: str | None) -> None:
    """Bind MODOT_HOST_MCP_CONFIG (when provided) and trigger host_mcp.reload_from_env()."""
    if config_arg:
        raw_cfg = str(config_arg).strip()
        if raw_cfg and not raw_cfg.startswith(("{", "[")):
            raw_cfg = str(Path(raw_cfg).expanduser().resolve())
        if raw_cfg:
            os.environ["MODOT_HOST_MCP_CONFIG"] = raw_cfg
    if os.environ.get("MODOT_HOST_MCP_CONFIG"):
        try:
            from loop import host_mcp as _host_mcp
            _host_mcp.reload_from_env()
        except ImportError:
            logging.getLogger(__name__).warning("loop.host_mcp 不可用，跳过宿主 MCP 配置加载")
        except Exception as exc:
            logging.getLogger(__name__).warning("宿主 MCP 配置加载失败（%s）：%s", type(exc).__name__, exc)


def start_cli_quota_prewarm(*, delay: float = 1.5, stop_event: threading.Event | None = None) -> threading.Thread:
    """服务监听就绪后延迟预热 CLI 引擎与额度缓存，异常静默记日志不阻断启动。"""
    def _warm():
        try:
            if stop_event is not None:
                if stop_event.wait(max(0.0, float(delay))):
                    return
            elif delay > 0:
                time.sleep(float(delay))
            from loop import cli_engines as _ce_warm
            _ce_warm.list_all_engines_summary(include_quota=True)
        except Exception as exc:
            logging.getLogger(__name__).debug("CLI 额度后台预热异常（已忽略）：%s", exc)

    t = threading.Thread(target=_warm, daemon=True, name="cli-quota-prewarm")
    t.start()
    return t
